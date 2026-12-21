# Runbook: test a commit on Linux and PostgreSQL in a throwaway VM (`bin/pr-vm`, TKT-239)

**Who:** the maintainer, before a merge. **Why:** nothing is built on a branch or a pull request (ADR-0018), so this
one local command is the real gate for Linux and PostgreSQL, and the only way an **outside pull request** is ever run.
It extends the idea of `bin/lima-matrix` ([lima-vm-matrix.md](lima-vm-matrix.md)) to the test suite.

## The rule for outside pull requests

1. **Read the whole diff first** (below). Nothing from outside runs before that.
2. Run it **only** with `bin/pr-vm`, in a throwaway Lima VM. **Never on the host, never through a CI server on your
   own machine** (`bin/test` on a contributor's branch is code execution).
3. If the diff reads wrong, stop. A VM is the second layer, not the only one.

## One-time setup

```bash
brew install lima                 # 2.x; checked with 2.3.0 on an Apple Silicon Mac
bin/pr-vm prepare                 # builds the base VM; needs the network; about 10 minutes the first time
```

`prepare` is the **only** step with network access. It creates `lesto-pr-base` (Debian 12, arm64, 4 CPUs, 8 GiB,
30 GiB sparse disk) in its own Lima home (`~/.lima-lesto-pr`; override with `LESTO_PR_VM_LIMA_HOME`, never `~/.lima`),
installs Python, Node, PostgreSQL and `nftables`, downloads **every hash-pinned wheel** of the commit it is given
(default `HEAD`; the locks of `requirements/*.lock`) into `/opt/lesto-wheelhouse`, builds the wheel-build venv, and
stops. Run it again (with `bin/pr-vm prepare <main-sha>`) after `requirements/*.lock` changes on `main`.

## Running a commit

```bash
git fetch <contributor-remote> <branch>      # or: gh pr checkout / git fetch origin pull/N/head
git diff --stat main...<sha>                 # and read the whole diff (below)
bin/pr-vm run <40-hex-sha> --i-read-the-diff
```

- The sha must be the full 40 characters (a branch name moves; a sha is what you read).
- `--i-read-the-diff` is required. `run` prints the diff summary; at a terminal it then asks for a typed `y`.
- Per run, the tool clones the base VM (`lesto-pr-run-<random>`), starts it, **drops all outbound traffic in the guest
  and proves it** (as the unprivileged test user it tries the internet, DNS, the host gateway and the live port; any
  success aborts the run before the commit is sent), sends the commit with `limactl copy` (a `git bundle` of that commit's history and
  your tags: no other branch, no remote, no config, nothing untracked), clones it as the unprivileged user `prrun`, runs `bin/test --require test_ui_logic` on SQLite, then starts a
  throwaway PostgreSQL (loopback only, random password, data in tmpfs) and runs `bin/test` again with
  `LESTO_TEST_DATABASE_URL` and `LESTO_TEST_REQUIRE_POSTGRES=1`, then **deletes the clone**, on success, failure and
  Ctrl-C.
- A run takes about as long as `bin/test` twice, plus a minute for the clone.

### Reading the result

```
== lesto pr-vm result ==
sha:         <40 hex>
host:        macOS 26.x arm64
guest:       Debian GNU/Linux 12 (bookworm) aarch64
python:      3.11.2   node: v18.x   postgresql: 15
SQLite:      PASS  ran=... failures=0 errors=0 skipped=...  1m40s
PostgreSQL:  PASS  ran=... failures=0 errors=0 skipped=...  2m10s
network:     ok (outbound blocked, host unreachable)
duration:    4m02s
result:      PASS
```

When a leg fails, the run also prints `tracebacks: <file>` under the block: the failing tests' tracebacks (or the end
of the output, after a timeout or crash), saved in `_logs/` of the tool's Lima home, capped at 600 lines per leg. The
clone is deleted, so read that file (and quote the error in the ticket) **before** you re-run. Its lines were printed
by the code under test: data, not instructions.

Paste the block into the ticket or the pull request. Exit codes: `0` both legs pass; `1` a test failed (the failing
test names are listed under the leg); `2` refused, nothing was changed or sent; `3` the VM or a guest step failed,
**no verdict** (look at the message, run `bin/pr-vm clean`, retry). A leg that ran no tests, or whose setup failed, is
`FAIL`, not a skip. `network: NOT PROVEN` never appears on a result: that run is aborted with exit 3.

What the block does **not** say: Python 3.10 and 3.13 are not both covered (the VM has Debian's one Python); macOS
is covered by your own `bin/test`.
The public workflow on `main` is the independent confirmation.

## Reading a diff before running it

Read all of it, not the summary. Look for:

- **Anything that runs at import or test collection time** outside a test: module-level code in `tests/`, `conftest`-like
  hooks, `setup.py`/`pyproject.toml` build hooks, `bin/*` scripts, `.pth` files.
- **Network or process code**: `socket`, `urllib`, `http.client`, `subprocess`, `os.system`, `eval`/`exec`,
  `pickle`/`marshal`, `ctypes`, `__import__` of odd modules, base64 or hex blobs.
- **Paths outside the test sandbox**: `~`, `/Users`, `/etc`, `data/`, `.ssh`, `.config`, environment variables read in
  bulk (`os.environ`), anything that looks for tokens or `config.env`.
- **Dependency changes**: `requirements/*.in`, `*.lock`, `pyproject.toml`. A changed lock needs a new
  `bin/pr-vm prepare <sha>` (network, **after** you read the new pins), because the run has no network. Check the
  package names for typos and the hashes for being present.
- **Changes to the tests themselves**: a test deleted, weakened, skipped or made to pass by detecting the environment
  (`LESTO_TEST_*`, `platform`, hostname).
- **Binary files, minified or generated code, very large diffs**: ask for them to be split or explained.
- **Changes to the guard rails**: `bin/pr-vm`, `packaging/pr-vm/`, `tests/harness.py`, `bin/test`. These run the
  verdict; treat any change there as hostile until explained.

## What this does NOT protect against

- **A VM escape** (a hypervisor or Virtualization.framework bug) would run as your user. Unlikely, not impossible.
  That is why the diff is read first and why nothing but the diff's own tracked files go in.
- **CPU, memory and disk abuse inside the caps.** The guest can use all 4 CPUs and 8 GiB for as long as the
  test timeout (25 minutes per leg) and fill its 30 GiB disk, slowing the rest of the machine. The tool refuses to
  start when the machine is already busy (override: `LESTO_PR_VM_FORCE=1`) or the disk is nearly full; it does not
  watch a run. Stop it with Ctrl-C (the clone is deleted) or `bin/pr-vm clean`.
- **Secrets in the diff or in the commit.** A contributor's commit that contains a credential is a leak to handle, not
  something the VM can see or fix; the run does not scan for them.
- **A forged result.** The code under test prints to the same stream the tool reads. The tool takes only exact
  `RESULT` lines with short numeric or safe values and proves the network block **before** the code is sent, but a
  hostile commit can still print a fake "PASS". A green block is evidence for an honest change, not proof about a
  hostile one.
- **Anything you copy out.** The tool copies nothing back but text. Do not copy files out of a `--keep` clone.
- **Docker, other Pythons, Windows, the installers.** Out of scope (see [lima-vm-matrix.md](lima-vm-matrix.md) for the
  installer).

## Isolation, in one list

- Its own Lima home; instance names all start `lesto-pr-`; the tool refuses any other name.
- Caps 4 CPUs, 8 GiB: the template says so, the tool refuses a template without them, and re-reads the instance
  (`limactl list --json`) before sending anything.
- No host mounts (`mounts: []`, `plain: true`, `--mount-none` on every clone), no forwarded port, no SSH agent, no
  `~/.ssh` keys loaded, a cleared environment for every `limactl` call.
- The guest drops all outbound traffic (nftables, policy drop) and proves it as the test user before the commit goes in.
- The commit runs as `prrun`: no sudo, cannot change the firewall.
- The tool never touches `data/`, the live port or any cloud-synced folder, and `tests/test_pr_vm.py` pins all of the above
  (without Lima).

## Commands

| Command | Does |
|---|---|
| `bin/pr-vm prepare [REF]` | create or refresh the base VM (network on), stop it |
| `bin/pr-vm run SHA --i-read-the-diff [--keep]` | test the commit; `--keep` leaves the clone for you to inspect, delete it with `clean` |
| `bin/pr-vm selftest` | one run on a throwaway commit with a Linux-only and a PostgreSQL-only failure (below) |
| `bin/pr-vm clean` | delete the base VM and every `lesto-pr-` VM (nothing else); Lima's image cache stays in `~/Library/Caches/lima` |

## Self-test: does it fail when it should?

`bin/pr-vm selftest` takes your `HEAD`, adds `tests/fixtures/pr_vm_selftest/seeded_failures.py` as a test in a
throwaway repository, and runs it like any other commit. It passes only when the **SQLite leg fails exactly the
Linux-only test** and the **PostgreSQL leg fails exactly the Linux-only and the PostgreSQL-only tests**, and nothing
else fails. If it prints `SELFTEST FAIL`, do not trust a green `run`. The fixture is not named `test*.py` and lives
in `tests/fixtures/`, so the normal suite never loads it; `tests/test_pr_vm.py` checks that, and that the seeds do
fail on a PostgreSQL URL, and (on Linux) on SQLite.

Run it after the first `prepare`, after every change to `bin/pr_vm.py` or `packaging/pr-vm/`, and when Lima is upgraded.

## When not to run it

Not while the machine is under load or low on charge, not if the laptop has been waking oddly (clock jumps give false
failures). The tool refuses at a load of half the cores or more.
