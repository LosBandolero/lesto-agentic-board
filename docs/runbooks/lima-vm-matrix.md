# Runbook: the Linux installer VM matrix (Lima)

**Who:** SRE and QA (TKT-204, TKT-207), with the owner's go-ahead for the first run. **Tickets:** TKT-191 (the
hardware question, item 2), TKT-198 and TKT-201 (the installer and uninstaller under test), TKT-204 and TKT-207 (the
matrix and the manual run). **Design:** ADR-0013, "Testing the two Linux architectures".

Containers cannot test a service installer: systemd needs a real VM. This page runs `install.sh` and `uninstall.sh`
inside four throwaway Linux VMs on the CI/dev Mac, one per supported distribution, and prints a pass/fail table.

| Name (`bin/lima-matrix`) | Distribution | Template |
|---|---|---|
| `debian12` | Debian 12 | `packaging/lima/debian-12.yaml` |
| `ubuntu2404` | Ubuntu 24.04 | `packaging/lima/ubuntu-24.04.yaml` |
| `rocky9` | Rocky Linux 9 (stands in for RHEL and Alma 9) | `packaging/lima/rocky-9.yaml` |
| `fedora` | Fedora, current release (45 today) | `packaging/lima/fedora.yaml` |

## Scope

- **In:** Linux **arm64**, run natively (Apple's Virtualization.framework, no emulation), with the real distribution
  images (pinned and checksummed by Lima's own image templates) and real systemd.
- **Out: x86_64 guests.** They would run under QEMU emulation: very slow (minutes per step, timeouts that mean
  nothing) and not what this script is built for. The x86_64 zip gets its one emulated full run by hand
  (ADR-0013, TKT-204) or on real x86_64 hardware when there is some (TKT-192).
- **Out: macOS and Windows.** The macOS installer is tested in a macOS VM or on a clean Mac (ADR-0013); Windows is
  v1.1.0. Neither is Lima's job.
- **Out: PostgreSQL.** The smoke uses the default SQLite install. The PostgreSQL leg needs the CI Postgres and is
  a separate TKT-204 item.

## Isolation: why this is safe next to the live board

The Mac that runs these VMs may also run the live board (port 7777, `data/`). The setup is built so that a VM
cannot reach any of it:

- **No host mounts.** The templates start `plain: true` (no guest agent) and say `mounts: []`. No home folder, no
  checkout, no `data/`, no cloud-synced folder. Lima's default template would mount `~`; the matrix never uses it.
- **No forwarded ports.** `plain: true` plus a rule that ignores every guest port. The VM's own web server (the
  installed Lesto, on the port its `config.env` chose, not 7777) is reachable only from inside the VM.
- **SSH only.** `limactl shell` and `limactl copy` are the only channels. The zip and the guest script go in with
  `limactl copy`; the SSH agent is not forwarded and the host's `~/.ssh` keys are not loaded.
- **Its own Lima home.** `LIMA_HOME` is `~/.lima-lesto-matrix` (override with `LESTO_MATRIX_LIMA_HOME`), never
  `~/.lima`, and every instance is named `lesto-mx-<distro>`; `destroy` refuses any other name.
- `tests/test_lima_matrix.py` fails the build if a template gains a mount, a port forward, the live port or a live
  path, or the script gains a limactl verb outside `validate create start stop delete list copy shell`.

## Prerequisites

- An Apple Silicon Mac (the script refuses anything else) with `limactl` 2.x (`brew install lima`; checked with
  2.3.0). `bin/lima-matrix` finds it on `PATH`.
- **Disk:** 40 GiB free (the script refuses with less). Each VM disk is capped at 10 GiB and sparse; expect about
  2-3 GiB per VM in use after an install, plus about 2 GiB of cached images, so roughly 10-12 GiB real for all four.
- **CPU and memory:** each VM is capped at 2 vCPU and 2 GiB. `create` starts all four (8 vCPU, 8 GiB nominal);
  `smoke` runs them one at a time and stops each when done, so a smoke run uses 2 vCPU and 2 GiB at a time. Stop the
  VMs when you are not testing (`limactl stop`, or let `smoke` do it) so they do not take memory from the board.
- **Network** for the first `create` (four image downloads, about 2 GiB in all), for the guests' time sync and for
  `smoke` to install `unzip` in a guest that lacks it; the
  installed Lesto itself needs none.
- A built **linux-arm64 zip**: `releases/<version>/lesto-<version>-linux-arm64.zip` from a release build (or a
  rehearsal build). The zip must contain `install.sh` and, for the uninstall steps, `uninstall.sh` (TKT-201).

## When not to run it

Do not run the matrix while the live board is under heavy load, while the laptop is on battery or low on charge,
or if it has been sleeping and waking oddly: the VMs compete with the board for CPU, memory and disk, and a VM that
stalls across a sleep gives false failures (clock jumps, health timeouts). `create` and `smoke` refuse when the load
average is at or above half the cores (override with `LESTO_MATRIX_FORCE=1`, only if you know the Mac is idle).
Nothing in the matrix touches the live service, `data/`, the port 7777 or a cloud-synced folder, and it never needs the live
checkout to restart.

## How to run it

```sh
bin/lima-matrix create                     # all four, first time: downloads the images, boots the VMs
bin/lima-matrix list                       # distros and the state of each VM
bin/lima-matrix smoke --zip releases/1.0.0/lesto-1.0.0-linux-arm64.zip
bin/lima-matrix smoke rocky9               # one distro, newest zip under releases/
bin/lima-matrix destroy                    # delete the VMs and their disks when you are done
```

`smoke` does, per distribution, inside the VM and as root: unpack the zip (with `unzip`, installed from the distro's repositories if absent, so modes and symlinks survive; a failed unpack or a zip without `install.sh`/`uninstall.sh` stops that distro with `install` FAIL); `install.sh --unattended --yes`;
`lesto service status` says running; the port is **read from `/etc/lesto/config.env`** and must be listening;
`GET /api/v1/health` answers 200; **admin** (`lesto setup --first-admin --admin smoke-admin --password-stdin` as root
creates the first administrator: nothing under the data dir may belong to anyone but `lesto`, `lesto user list
--local` shows the user both as root and as the service account, a second run creates nothing, and health still
answers 200; TKT-257); **repair** (`install.sh` run again over the running install: the port must not
move and the service must come back healthy); `uninstall.sh` (the unit file, the process and the port are gone, the
program tree is removed, the data and settings are kept); then `uninstall.sh --purge --yes` (data, settings, logs
and the `lesto` account are gone too, and again no unit, process or port). It prints a table:

```
DISTRO       install  status   port     health   admin    repair   uninstall purge
debian12     PASS     PASS     PASS     PASS     PASS     PASS     PASS      PASS
...
```

Any cell that is not `PASS` makes the exit code 1; the per-distro logs (the last lines of every `install.sh` and
`uninstall.sh` run included) are in the temp folder the script prints. A VM that is left broken is not repaired:
`destroy` it and `create` again, it takes minutes. The repair step re-runs the same zip (same version, no snapshot or migration). A real old-to-new upgrade
(install version N, then N+1 over it, data kept, migration run), a kill and restart, and the PostgreSQL leg are manual
QA items in TKT-207 until they are added. The script reads the guest's output only through a whitelist (known step
names, PASS/FAIL/SKIP); nothing the guest prints is evaluated on the Mac.

## Cost, in short

First run: about 10 minutes for `create` (downloads), then roughly 2-4 minutes per distribution for `smoke`.
Later runs reuse the VMs. A full matrix leaves about 10-12 GiB on disk until `destroy`.
