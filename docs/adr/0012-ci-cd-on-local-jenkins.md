# 0012. CI/CD on a local Jenkins; GitHub Actions removed

- Status: **Superseded by [ADR-0014](0014-ci-through-foreman.md) (2026-12-04, TKT-217)**; Jenkins is removed. Removing
  GitHub Actions stands. Before that: accepted (2026-11-11), amended the same day: Jenkins moves from the old server to the live laptop (`<live-host>`) (Q1 superseded; §8). The owner answered Q1–Q5 (see "Owner decisions"). Implementation
  details are refined in the tickets by sre-engineer (Tomas) and qa-automation-engineer (Kenji).
- Date: 2026-11-11
- Deciders: the owner (owner: "get rid of GitHub Actions, I do not see sense to pay for it; set up local
  Jenkins; use local Jenkins for the CI/CD needs"), software-architect (design)
- Number: 0011 is reserved for the frontend TypeScript tooling (TKT-128), so this is 0012.
- Tickets: epic TKT-146: TKT-147 (install and operate, Tomas), TKT-148 (agents, Tomas), TKT-149 (Jenkinsfile, Kenji), TKT-150 (`bin/deploy`, Leo), TKT-151 (Deploy job, Tomas), TKT-152 (remove Actions, Tomas), TKT-154 (decommission the mini), TKT-155 (move Jenkins to `<live-host>`). Re-homed: TKT-69, TKT-123, TKT-144, TKT-62, TKT-128.

## Context

CI today is `.github/workflows/test.yml`:

- `bin/setup` + `bin/test` on Ubuntu and macOS, each on Python 3.10 and 3.13, with node on Linux for
  the UI logic tests.
- A Postgres job on 15.19 and 18.6 service containers, with `LESTO_TEST_REQUIRE_POSTGRES=1` (Kenji's
  gate: it fails unless the Postgres tests ran and none was skipped).

The repository `LosBandolero/lesto` is private, so Actions minutes are billed, and macOS minutes cost
the most. The owner wants it gone, and CI/CD on a local Jenkins.

**Facts that shape the design:**
- **The live board** runs on the MacBook Pro `<live-host>` as a LaunchAgent: on port 7777, at
  https://<live-host>.<tailnet>.ts.net/. It is unreachable while the laptop sleeps.
- **The old server** is switched off. CLAUDE.md says never run *Lesto* on both machines, because both
  would write the same iCloud mirror. That rule is about the live server. CI's throwaway servers use
  temp dirs, random ports and a stripped environment (`tests/harness.py`), and never touch `data/` or
  the mirror.
- **Today's flow is manual:** agents work in worktrees, the architect approves, the coordinator merges
  to main after `bin/test`, then runs `bin/restart` on the live machine. CLAUDE.md requires
  `bin/test` to pass before every push.
- **GitHub can't reach the tailnet.** Nothing on our machines is exposed to the internet (TKT-57,
  ADR-0005).

## Decision

### 1. Where Jenkins runs

| Option | For | Against |
|---|---|---|
| **A. The old server as a dedicated CI box** (recommended) | Always on (no lid to close), with `pmset autorestart` after outages. Builds can't slow the live board or reach its data: isolation by machine. One Docker VM for the Linux and Postgres stages without eating the laptop's memory. | It has to be switched on and kept as a CI-only machine: the old `com.lesto.server`/`com.baton.server` LaunchDaemon must be removed (`bin/install-service --uninstall`), so it can **never** run the live board or write the mirror. Deploys reach `<live-host>` over SSH on the tailnet, so only when `<live-host>` is awake. |
| **B. The laptop `<live-host>`, next to the live board** | No second machine. Deploy is local. | CI only runs while the lid is open; polling catches up on wake, so it's acceptable but slow. A full run (about 100 servers on SQLite, two Postgres containers, a Docker VM of 4 to 6 GB) competes with the live board for CPU and memory. Isolation from `data/` relies on a separate macOS user and the harness's `assert_safe`. |
| C. A Linux box or VM | Cheap Linux runs | No macOS stage (the `jsc` UI tests, the launchd paths) without a Mac agent anyway; one more machine to run. |

**Recommendation: A**, with B as the fallback if the owner doesn't want the mini on (owner question
Q1). The rest of this ADR holds for both; the differences are noted.

**On either machine:**
- **A separate macOS user, `ci`, runs the agent workspace.** Builds can't read the owner's home,
  `data/` or iCloud Drive, and the harness's `assert_safe` is the second line.
- **The controller runs no builds** (0 executors). Builds run on agents: one **macOS agent** (the
  `ci` user, launched by the controller on localhost) and **Docker agents** for Linux and Postgres.
- **The Jenkins port is 8090**, bound to 127.0.0.1. It is never 7777, which belongs to Lesto, and
  never 8080, which is too often taken.
- **The UI is reachable only over Tailscale**, with `tailscale serve --https=8443 8090` on the CI host.
  Lesto's own `serve` on 443 is untouched.

### 2. Installation and management

- **Java:** Temurin 21 (`brew install --cask temurin@21`). Jenkins LTS supports Java 17 and 21; we
  pin 21.
- **Jenkins:** Homebrew `jenkins-lts`, run as a **LaunchDaemon with `UserName jenkins`** on the mini
  (it starts at boot, without a login, like Lesto's old daemon), or as a LaunchAgent on `<live-host>`.
  - Arguments: `--httpListenAddress=127.0.0.1 --httpPort=8090`.
  - `JENKINS_HOME` is `/Users/jenkins/.jenkins` (mode 700).
- **Docker:** **Colima** (`brew install colima docker`). It's free, headless and starts from launchd.
  Docker Desktop also works but brings a GUI and a licence to think about. Images are pinned by
  digest:
  - `python:3.10-slim` and `python:3.13-slim` (plus node 22 in a small derived image)
  - `postgres:15.19` and `postgres:18.6`
- **Configuration as code:**
  - **JCasC:** `ci/jenkins/casc.yaml` holds the security realm, authorization, agents, the Docker
    cloud, the credentials *references* and the jobs.
  - **Plugins:** `ci/jenkins/plugins.txt` with **pinned versions**, installed by
    `jenkins-plugin-manager`. The list is kept minimal:
    `configuration-as-code`, `workflow-aggregator`, `git`, `workflow-multibranch`, `credentials-binding`,
    `ssh-credentials`, `matrix-auth`, `docker-workflow`, `timestamper`, `ws-cleanup`.
  - **The pipeline:** a `Jenkinsfile.build` at the repo root.
  - The repo holds everything except secrets, so Jenkins can be rebuilt from scratch.
- **Backups:**
  - A nightly `tar` of `JENKINS_HOME` *without* `workspace/`, `builds/` and caches. It keeps
    `secrets/`, `credentials.xml` and the encrypted keys.
  - It goes to the CI host's local backup dir, with tiered retention like Lesto's. It is **not** in
    the Lesto iCloud mirror.
  - Build history is disposable.
- **Updates:**
  - Jenkins LTS and plugins are updated **monthly**, and within days of a Jenkins security advisory
    (subscribe to the advisories).
  - Each update is a reviewed change to `plugins.txt` / the Homebrew pin, applied by Tomas with a
    runbook.
  - Java and Colima are patched via Homebrew on the same cadence.

### 3. Triggering and repository access

- **SCM polling** of `LosBandolero/lesto` every **5 minutes** (`H/5 * * * *`, owner decision Q3), as a **multibranch
  pipeline**: `main` plus any pushed branch. A poll is one `git ls-remote`, which is cheap.
- **Rejected: a webhook relay** (smee.io, Tailscale Funnel, a reverse proxy). It would put an
  internet-reachable endpoint in front of Jenkins for a 2-minute gain.
- **Read access:** a **read-only deploy key** (SSH) on the repository, stored as a Jenkins
  credential. It is never in the repo, in JCasC or in logs.
- **Optional commit statuses (owner question Q4):** a separate fine-grained token with only "Commit
  statuses: write" on this one repo, also a Jenkins credential. The final pipeline step posts
  success or failure for the built SHA via the REST API, which is free. A token failure never fails
  the build.

### 4. The pipeline (replaces `.github/workflows/test.yml`)

`Jenkinsfile.build`, declarative, in parallel stages with per-stage timeouts. Nothing is cached between runs:
the venv is built from the hash-pinned lock each run, and template databases are rebuilt (ADR-0010
A.4).

| Stage | Agent | What |
|---|---|---|
| macOS, Python 3.13 | macOS agent (`ci`) | `bin/setup --python <brew python3.13>`, `bin/test` (UI tests in `jsc`) |
| macOS, Python 3.10 | macOS agent | the same, on `python@3.10` (the oldest supported version) |
| Linux, Python 3.10 | Docker `python:3.10-slim` + node 22 | `bin/setup`, `bin/test` (UI tests in node) |
| Linux, Python 3.13 | Docker `python:3.13-slim` + node 22 | the same |
| PostgreSQL 15.19 | Docker: a Python 3.13 agent + a `postgres:15.19` sidecar on a per-build network | `bin/setup --postgres`; the harness tests, then the full `bin/test`, both with `LESTO_TEST_REQUIRE_POSTGRES=1` (Kenji's gate: Postgres tests ran, none skipped) |
| PostgreSQL 18.6 | the same with `postgres:18.6` | the same |
| Wheel | Docker `python:3.13-slim` | build the wheel and sdist with **hatchling pinned in a hashed build lock** (TKT-62); install into a fresh venv; `lesto serve` on a random port answers `/api/health` |
| DCO | Docker or macOS | every commit in the range has a `Signed-off-by` matching its author (TKT-144). See below. |
| Frontend typecheck (later) | Docker + node | `tsc --noEmit` (TKT-128, ADR-0011) |

**DCO without pull requests.**
- **Branch builds:** the range is the branch's commits not on `main`, as on a pull request.
- **`main` builds:** the range is the new commits since the last successful `main` build.
- The stage fails the build. Until outside contributions arrive (the public launch), it can warn only
  on `main` for commits by the owner's own agents. That's for Kenji to decide in TKT-144.

**The local gate stays.** `bin/test` must still pass before every push (CLAUDE.md). Jenkins is the
second line, and the only place the matrix (Linux, two Pythons, two Postgres versions, the wheel) runs.

### 5. CD: what "deploy" means here

**The live board is a git checkout on `<live-host>`, run by launchd.** A deploy is a new
`bin/deploy <sha>` script (Leo, in the repo and tested) run *on the live host*. Steps:

1. **Preflight.** Refuse unless:
   - `<sha>` is on `main`
   - its Jenkins build is green (the job passes the build result)
   - the live checkout is clean
2. **Remember** the current SHA and health's `schema_revision`.
3. `git fetch` and `git merge --ff-only <sha>`. **No `git pull` with merges** on the live checkout.
4. If `requirements/*.lock` changed: `bin/setup` (needs the network, which a deploy has).
5. `bin/restart`. Never `bin/install-service` (CLAUDE.md, TKT-5).
6. **Verify:** `/api/health` reports `ok`, `schema: current`, the expected `version`/`build`, and a
   reachable database; plus a few read-only smoke GETs (projects, one board).
7. **Rollback on failure:**
   - **If `schema_revision` didn't change,** roll back automatically: `merge --ff-only` can't go back,
     so `git reset --hard <previous sha>`, then `bin/setup` if needed, `bin/restart`, and verify
     again.
   - **If a migration ran,** do **not** roll the code back automatically. Older code on a newer
     schema stays up with `schema: "newer"` and 503s (ADR-0010 §4). Stop, keep the new code running if
     it serves at all, and alert. A human chooses between fixing forward and restoring the
     pre-migrate snapshot (`bin/restore`), which loses writes made since.

**Must-preserve rules hold:**
- the deploy goes through `bin/restart` (launchd starts the new process; bind first, instance lock,
  integrity check, migrations with their pre-migrate snapshot)
- it never touches `data/` itself
- there is only ever one live instance

**Who presses the button (owner question Q2).** Recommendation: a **manual "Deploy" job** with an
approval step (Jenkins `input`). It offers the last green `main` SHA by default. It is **not**
automatic on every green `main` build, at least in M1:
- the board is the team's live tool
- migrations are one-way
- a deploy that lands while agents are writing is a deliberate act today

Automatic deploys of green `main` builds that contain no new migration could follow once deploys
have been boring for a while.

**Reaching the live host.** With option A, the Deploy job SSHes from the mini to `<live-host>` over the
tailnet:
- a dedicated key, a Jenkins credential, restricted on `<live-host>` with
  `command="bin/deploy …",no-port-forwarding` in `authorized_keys`
- it runs only when `<live-host>` is awake; otherwise it fails clearly

With option B, the job runs `bin/deploy` locally as the owner's user via a narrowly scoped `sudo -u`
rule, the only crossing from the `ci` user to the live user.

### 6. Removing GitHub Actions

**Done on 2026-11-11 (owner decision Q5: delete now, commit 6315035).** The trade-off is accepted: there is no CI at all until Jenkins is up. The local `bin/test` gate before every push is the only check meanwhile. What was planned and done:

- Delete `.github/workflows/test.yml` (and `.github/workflows/` if empty).
- README: drop the Actions badge. If commit statuses are on (Q4), say "CI: local Jenkins, status on
  each commit"; otherwise describe CI in a sentence. Replace the CI paragraph (README "Tests",
  CONTRIBUTING "CI") with the Jenkins pipeline, the stage list and how to run the same stages
  locally.
- **Where CI status shows:**
  - the Jenkins UI over Tailscale (https://<ci-host>.<tailnet>.ts.net:8443/)
  - optionally, commit statuses on GitHub (Q4), which show as a check mark on each commit
  - a red `main` build also posts a comment on the ticket named in the commit, through Lesto's API
    with a token (once TKT-84 lands); until then, the Jenkins UI only

### 7. Security

- **Authentication and authorization:**
  - Jenkins' own user database, with **no anonymous access** (not even read).
  - Matrix authorization: one admin (the owner), and a read/build role if agents ever need to
    trigger builds.
  - Sign-up is off.
- **Protections:** CSRF protection on (the crumb issuer, Jenkins' default), and agent → controller
  access control on. The controller has 0 executors.
- **Network:** port 8090 is loopback-only; the UI goes through Tailscale. Agents are local only: the
  macOS and Docker agents as `ci`, connecting to the local controller over WebSocket (§8).
- **Isolation of agents:**
  - The `ci` user has no access to the owner's home, `data/` or iCloud Drive.
  - Docker agents run as non-root, with no host mounts besides the workspace and no Docker socket
    inside the build.
  - Postgres sidecars are on a per-build network.
- **Secrets:**
  - The deploy key, the status token and the deploy SSH key live only in Jenkins' credentials store,
    bound per step with `withCredentials`.
  - Builds never echo them. Test secrets are throwaway values (the Postgres sidecar password).
- **Updates:** see §2, monthly plus advisories. The update runbook is part of Tomas's ticket.

## Alternatives considered

- **Keep GitHub Actions on a cheaper plan, or self-hosted runners.** Self-hosted runners avoid
  minutes but still tie us to Actions' YAML and a runner token. The owner asked for Jenkins
  explicitly.
- **Other local CI** (Woodpecker, Drone, Buildkite agents). Lighter than Jenkins, but the owner chose
  Jenkins, and it handles a macOS agent plus Docker well.
- **A webhook relay for instant builds.** Rejected (§3).
- **Automatic CD on every green `main` build.** Not in M1 (§5, Q2).

## Consequences

- CI runs only while the CI host is on. With option B, it also stops while the lid is closed.
  Polling catches up.
- The team owns a Jenkins: updates, plugin pinning, backups. That is about one Tomas-hour a month,
  plus advisories.
- CI configuration moves from YAML to `Jenkinsfile.build` + JCasC. Kenji's gates move as they are.
- Deploys become repeatable and verifiable, with a defined rollback rule around migrations.
- macOS CI becomes free; it was the expensive part on Actions.

## Owner decisions (2026-11-11)

| # | Question | Decision |
|---|---|---|
| Q1 | Which machine runs Jenkins | **The old server as a dedicated CI box**, as recommended. Its old Baton/Lesto service is uninstalled first, so it can never run the board or write the iCloud mirror. The owner switches it on and gives remote access (TKT-147). |
| Q2 | Automatic or manual deploy | **A manual "Deploy" button with approval**, as recommended (§5, TKT-151). |
| Q3 | Polling interval | **5 minutes** (`H/5`), not the recommended 2. |
| Q4 | Commit statuses to GitHub | **Yes**, as recommended: a fine-grained token with only "Commit statuses: write" on `LosBandolero/lesto` (§3). |
| Q5 | When to delete the Actions workflow | **Now**, not after three green Jenkins runs. Done in commit 6315035: `.github/workflows/test.yml` deleted, the README badge dropped, the CI sections of README and CONTRIBUTING rewritten. **Until Jenkins runs, there is no CI**; tickets waiting on CI (TKT-69, TKT-123) stay in `in_test`. Turning Actions off in the repository settings is optional now that no workflow exists. |

## Owner decision update (2026-11-11, later): Jenkins moves to the live laptop (`<live-host>`)

**Q1 is superseded.** The old server isn't reliable: after a power outage someone must start it by hand.
A real outage took it offline mid-build, and `pmset autorestart` didn't bring it back. Owner: "use the
MacBook Pro for Jenkins." Jenkins now runs on **`<live-host>`**, the same machine as the **live board** (the
LaunchAgent `com.baton.server`, `data/lesto.db`, 127.0.0.1:7777, Tailscale serve 443→7777, run from
`.venv` on Homebrew `python@3.15`).

**Facts about `<live-host>`:**
- Apple Silicon arm64, 10 cores, 64 GB RAM, 451 GB free, macOS 27.
- Homebrew at `/opt/homebrew` with arm64 bottles, so no source builds. No MacPorts.
- Port 8090 is free.
- The user's Java 25 and Corretto 8 are present but unsuitable: Jenkins needs 17 or 21.
- It sleeps when idle or when the lid closes, so CI pauses then, like the board.

Q2–Q5 stand.

**What carries over from the mini (TKT-147/148):** JCasC, the pinned plugins, the Colima images and
the agent contract, the backup script and the credentials procedure, all in `ops/jenkins/` and
`docs/runbooks/jenkins.md`. Accepted deviation: the path is `ops/jenkins/`, not the `ci/jenkins/`
in §2. (Superseded by TKT-60, 2026-11-12: host-specific setup is not in this repository. It lives in
the CI host's private ops repo, `<ops-repo>/jenkins/`; only the Deploy job's generic helper stayed, as
`ci/deploy-job.py`, and bin/deploy reads its target from `~<owner>/.config/lesto/deploy-target.conf`.)
What changes is the install method (Homebrew instead of MacPorts) and everything about co-hosting below.

### 8. Running CI next to the live board (the main design constraint now; TKT-155)

The live board must never notice CI: not its data, its Python, its port, its CPU or its uptime.

**Users and files**
- **Two standard (non-admin) users**, `jenkins` (controller, `JENKINS_HOME` in its home) and `ci`
  (build agent, uid/gid 600 per the agent contract), each with a home of mode 700.
- **Deny ACLs, not `chmod`** (owner decision Q8: the home and `data/` keep their POSIX modes).
  macOS evaluates ACL entries before POSIX permissions, and an explicit deny wins:
  - **On `/Users/<owner>`:** for each of `jenkins` and `ci`,
    `chmod +a "user:<u> deny list,search,readattr,readextattr,readsecurity"`. With `search` denied on
    the home, neither user can traverse into *anything* beneath it, whatever the children's modes.
    No inheritance is needed for that.
  - **Second line, explicitly:** the same deny, **without inheritance flags**, on the live checkout
    `~/<checkout>` and on `.venv/` (TKT-155, as built). The `<live-host>` script adds these; Tomas's mini
    script already set the home deny. A traversal deny on a directory is enough, because nothing
    beneath it can be reached.
  - **No ACL entry ever lands on the live database files.** There is no inherited ACL anywhere above
    or on `data/`, so `lesto.db`, its `-wal`/`-shm`, snapshots and quarantine copies (all created
    fresh by `os.replace`) carry no ACEs. The check script asserts that `ls -le data/lesto.db` shows
    none.
  - **iCloud Drive is never touched** (owner instruction, 2026-11-11). No ACL, file, symlink, extended
    attribute or setting is applied to anything under `~/Library/Mobile Documents`
    (`com~apple~CloudDocs`) or to the live board's mirror folder. The home deny already keeps
    `jenkins` and `ci` out of it, because they can't traverse the home.
  - The ACLs are applied by the owner's root step and are **idempotent**: re-running doesn't stack
    entries.
- **Proof, every time:**
  - A check script runs as `jenkins` and as `ci`. It must fail to list, traverse or read each path:
    the home, the checkout, `data/lesto.db`, `.venv/bin/python` and `~/.ssh`. For iCloud it only
    **tests**, read-only as those users, that listing `~/Library/Mobile Documents` fails. It never
    creates, modifies or sets attributes on anything there.
  - It runs at install time, **and as the first step of every Jenkins build** (cheap). Drift, for
    example a tool resetting permissions or `chmod -N`, then fails the build instead of going unnoticed.
- **Residual risks, stated honestly:**
  1. **The live board's API on 127.0.0.1:7777 is reachable by any local user.** Token-free mode (O2)
     trusts loopback, and the filesystem ACLs don't cover a socket, so a buggy or hostile build could
     read or write the live board over HTTP. That was equally true with `chmod 700`. **Mitigation:**
     a `pf` anchor (`/etc/pf.anchors/lesto-ci`, loaded by the owner's root step) blocks users
     `jenkins` and `ci` from `127.0.0.1` and `::1` port 7777, and from the tailnet (100.64.0.0/10)
     on ports 443 and 7777. The check script proves a `curl` to the board fails as `ci`. Once tokens
     exist (TKT-84), requiring a token on the live instance closes this fully; that is the owner's
     O2 decision to revisit.
  2. **Paths outside the home are readable by default.** `/opt/homebrew` (including `python@3.15`)
     and `/Users/Shared` are world-readable but not writable by `jenkins`/`ci`. Reading them is
     harmless. The deploy sudo rule is the only write path to the owner.
  3. **ACLs can drift.** Tools or a macOS update may rewrite permissions. That is why the check runs
     on every build.
  4. **Same machine, same kernel.** A local privilege escalation in macOS would defeat any user-level
     isolation. Keep macOS updated; the CI users have no admin rights and no sudo except the one
     deploy rule.
  5. **Docker containers** see only the workspace (no other host mounts, no Docker socket). Colima's
     VM runs as `ci`, so it inherits the same denies.
- **Builds use their own clone** of the repository (the deploy key), in `ci`'s workspace, never the
  live checkout. The harness's `assert_safe` is the second line.

**Python and Homebrew: the live `.venv` must never move**
- The live `.venv` links to Homebrew `python@3.15`. **`brew pin python@3.15`** (owner step), so no
  `brew upgrade` can replace it.
- Every install for CI runs with `HOMEBREW_NO_AUTO_UPDATE=1`, `HOMEBREW_NO_INSTALL_UPGRADE=1` and
  `HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK=1`, and names its formulae explicitly. **Never a bare
  `brew upgrade`.**
- **CI's Pythons** are separate formulae, `python@3.10` and `python@3.13`, also pinned once
  installed. The Linux stages use container Pythons.
- **Java:** `openjdk@21` from Homebrew (an arm64 bottle) or the Temurin 21 cask, with `JAVA_HOME`
  set explicitly in the Jenkins launchd plist. The user's Java 25 and Corretto 8 are left alone.
- **Jenkins:** Homebrew `jenkins-lts` at the version that fixes the 2026-10-28 advisory (≥ 2.580.2),
  pinned. Updates follow the runbook only.
- Homebrew belongs to the owner, so installs and upgrades run as the owner, during an owner step or
  with Tomas's prepared commands. `jenkins` and `ci` never run `brew`.

**Processes, ports and resources**
- **Jenkins:** a LaunchDaemon with `UserName jenkins`, `--httpListenAddress=127.0.0.1 --httpPort=8090`.
  The controller has 0 executors.
- **UI over Tailscale:** `tailscale serve --https=8443 http://127.0.0.1:8090`. **443→7777 stays
  untouched**, and a check after every serve change asserts both mappings.
- **Concurrency: at most 2 executors in total**, as two agents, because one node can't split its
  executors by label: `<host>-ci-macos` (label `macos`, 1 executor) and `<host>-ci-docker` (label
  `docker`, 1 executor), both running as `ci`. A full matrix queues behind them.
- **Agents connect over WebSocket** to the controller's own HTTP port (127.0.0.1:8090), not over SSH.
  Remote Login stays off on the laptop, and no inbound agent TCP port (50000) is opened. The agent
  secrets live in `ci`'s home (mode 700). The agents are started by launchd as `ci`, under
  `taskpolicy -b`/`nice`.
- **Colima is capped at 4 CPUs and 8 GB RAM.** It runs as user `ci`. Its VM process and the macOS
  agent run with **background QoS** (`taskpolicy -b`, which on Apple Silicon also prefers the
  efficiency cores), plus `nice -n 10`. That leaves the performance cores to the live board and the
  owner.
- **Test servers** bind random ports via the harness, never 7777 or 8090.
- **Disk:** build records are kept for the **last 50 builds on `main` and the last 20 on other branches** (`buildDiscarder` in the `Jenkinsfile.build`). Colima's disk is capped at **40 GB** (as built), enough for the pinned images and per-run containers. Raise it in the runbook if `docker system df` approaches the cap.

**All CI storage is on the local SSD; nothing is in iCloud or any synced folder** (owner instruction,
2026-11-11: "make sure iCloud is not touched in any way; we have enough SSD"):

| What | Path (local SSD) |
|---|---|
| `JENKINS_HOME` (config, credentials, build records) | `/Users/jenkins/.jenkins` |
| Jenkins backups | `/Users/jenkins/backups` (tiered retention) |
| Jenkins logs | `/Users/jenkins/logs` (launchd stdout/stderr, rotated) |
| Agent workspaces and checkouts | `/Users/ci/workspace` |
| Agent caches and temp (pip, harness temp dirs, `TMPDIR`) | `/Users/ci/.cache`, `/Users/ci/tmp` |
| Colima VM disk, images and containers | `/Users/ci/.colima` (and Lima's `/Users/ci/.lima`) |
| Jenkins and CI binaries | `/opt/homebrew` (owner-owned, read-only to `jenkins`/`ci`) |

- The `jenkins` and `ci` users have no Apple ID, so there is no iCloud Drive for them at all, and
  their homes are plain local directories.
- None of these paths is under `~/Library/Mobile Documents`, the live board's mirror folder or any
  synced folder.
- The install script checks each path resolves outside them (`realpath`), and refuses otherwise.
- **The mirror is out of bounds.** No CI component reads or writes `LESTO_MIRROR_DIR` or
  `BATON_MIRROR_DIR`:
  - Jenkins and the agents don't set them; the launchd plists and JCasC define no `LESTO_*`/`BATON_*`
    variables except what a stage sets explicitly for tests.
  - The test harness strips every `LESTO_*`, `BATON_*` and `TICKETING_*` variable, and `assert_safe`
    refuses any path inside iCloud Drive or `data/`. That stays as it is on `<live-host>`.
  - A pipeline guard step fails the build if either variable is set in the agent's environment.

**Sleep.** On mains power `<live-host>` no longer sleeps (owner decision Q6: `pmset -c sleep 0 disksleep 0`).
On battery or with the lid closed, Jenkins, its agents and the board all pause. The 5-minute polling
catches up on wake, and a build cut off by sleep is marked aborted and re-runs on the next poll.

**Deploy on the same machine (supersedes §5 "Reaching the live host").** There's no SSH between
machines any more. The Deploy job (TKT-151) runs on the macOS agent as `ci`, and crosses to the owner
through **one sudo rule**, `/etc/sudoers.d/lesto-deploy` (root:wheel 0440), installed by
`<ops-repo>/jenkins/<live-host>/root-setup.sh` step 3b (visudo-checked before and after) and revoked by `rollback.sh`:

```
Cmnd_Alias LESTO_DEPLOY = /Users/<owner>/<checkout>/bin/deploy ^--require-green [0-9a-f]{40}$
Defaults!LESTO_DEPLOY env_reset, !env_keep, !setenv, secure_path="/usr/bin:/bin:/usr/sbin:/sbin", umask=0022, runcwd=~
ci ALL=(<owner>) NOPASSWD: LESTO_DEPLOY
```

(`<owner>` and `<checkout>` are the CI host's real owner and checkout; root-setup.sh renders them.)

- `bin/deploy` (TKT-150) is owned by the owner and not writable by `ci`. It parses its arguments
  strictly: one 40-hex SHA, which must be on `origin/main` and have a green Jenkins result.
  Everything else in §5 applies unchanged: ff-only, `bin/setup` if locks changed, `bin/restart`,
  verification, and migration-aware rollback.
- **Arguments:** a sudoers regex (sudo 1.9.10+; `<live-host>` has 1.9.17p2) matches exactly `--require-green` and
  40 lowercase hex. A `*` would also match extra arguments. sudo matches the joined argument string, so
  bin/deploy's strict argv parser stays a required second layer.
- **Environment:** no SETENV; `env_reset` with `!env_keep` and `!setenv`; a fixed `secure_path`; `runcwd=~`,
  which also rules out `sudo -D`. What sudo still passes (TERM, safe LANG/LC_*/TZ, SUDO_*) reaches only the
  wrapper and `python -I`, and bin/deploy gives every child a fixed environment.
- **Who can write what it runs:** bin/deploy, every directory above it, and the files it runs are owned by the
  owner or root and writable by no one else. root-setup.sh refuses otherwise, and bin/deploy re-checks on every
  run. The interpreter's directory `/opt/homebrew/bin` is group-writable by admin, so `ci` and `jenkins` must
  never be in admin or staff (check.sh).
- **The boundary is bin/deploy, not the approval.** Any build that runs as ci can invoke the rule. It can deploy
  only a commit that is on origin/main, green, and a fast-forward of what runs now. The approval `input` is an
  operational control. Accepted residual risk (TKT-150): the status-writing token is bound in ci builds, so a
  compromised ci could mark an unbuilt main commit green.
- **Proof:** check.sh §8 tests the rule as ci with `sudo -n -l`, which runs nothing, and checks that `jenkins`
  has no rule.
- **Considered:** a spool directory watched by an owner LaunchAgent (no sudo). It is safer in theory,
  but it adds a daemon, a queue and result polling for one command. Rejected for now.

**The old server: decommission CI there (TKT-154)**
- When it's next on, stop and unload `org.macports.jenkins`, the Colima and backup daemons, and the
  `tailscale serve --https=8443` mapping.
- **It must never run Jenkins in parallel with `<live-host>`:** both would poll the same repo and post
  commit statuses twice.
- **Owner decision Q7:** the mini is off. The owner decommissions it himself whenever he next starts
  it, using Tomas's decommission script (TKT-154, owner's task, no deadline). Rotating the GitHub
  deploy key and status token after the move (TKT-155) already makes the mini's copies useless.

### Owner decisions (2026-11-11, after the move)

| # | Decision |
|---|---|
| Q6 | **Yes:** keep `<live-host>` awake on mains power, with `sudo pmset -c sleep 0 disksleep 0`. |
| Q7 | **The owner decommissions the mini himself** when he next starts it, with Tomas's script. No deadline. The never-in-parallel rule stands. |
| Q8 | **No `chmod 700`** on the home or `data/`. Isolation uses deny ACLs instead, plus a `pf` block of the live port for the CI users, with the residual risks listed in §8. |

### Questions for the owner (2026-11-11, after the move; answered above)

6. **Keep the MacBook awake on mains power?** Recommendation: **yes**,
   `sudo pmset -c sleep 0 disksleep 0` (on charger only; the display may still sleep, and battery
   behaviour is unchanged). The board and CI then stay reachable whenever it's plugged in. Closing the
   lid still sleeps unless an external display is used.
7. **The old server's CI files: keep or remove?** Recommendation: **unload everything now** (required),
   **keep the files 30 days** for reference, then remove MacPorts' jenkins/Java and `/opt/jenkins-ci`.
8. **Close your home directory to other users** (`chmod 700 /Users/<owner>`)? Recommendation:
   **yes**. It's the base of the isolation between CI and the live board; nothing on the machine
   needs other users to read it.

## Questions for the owner (answered above, kept for the record)

1. **Which machine runs Jenkins?** Recommendation: **the old server as a dedicated CI box**, with the old
   Lesto daemon uninstalled. It's always on and keeps builds away from the live board. Fallback: the
   MacBook, as a separate `ci` user.
2. **Deploy: automatic on green `main`, or a manual "Deploy" button?** Recommendation: **manual, with
   an approval step**, defaulting to the last green `main`. Revisit automatic deploys (without
   migrations) later.
3. **Polling interval.** Recommendation: **2 minutes** (`H/2`). A poll is cheap, and a webhook would
   need an internet-facing endpoint.
4. **Post commit statuses to GitHub?** Recommendation: **yes.** It's free, needs a token limited to
   "commit statuses: write" on this repo, and shows CI results on GitHub without exposing Jenkins.
5. **When to delete `.github/workflows/test.yml`?** Recommendation: **after three green Jenkins runs on
   `main`**, so CI never has a gap. Workflows that would bill can be disabled at once in the repo
   settings (Actions → disable), before the file is deleted.
