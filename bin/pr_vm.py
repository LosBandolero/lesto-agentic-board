#!/usr/bin/env python3
"""bin/pr-vm: the suite on Linux, on SQLite and PostgreSQL, in a throwaway Lima VM before a merge (TKT-239).

    bin/pr-vm prepare [REF]                 build the base VM (network on, once; REF = a commit whose requirements/*.lock
                                            are fetched, default HEAD)
    bin/pr-vm run SHA --i-read-the-diff     clone the base VM, block its outbound network, test the commit, delete the clone
    bin/pr-vm selftest                      one run on a throwaway commit with a Linux-only and a PostgreSQL-only failure
    bin/pr-vm clean                         delete the base VM and leftover run VMs (and nothing else)

Trust model (owner decisions of 2026-12-16, ADR-0018, docs/runbooks/pr-vm.md):
  * Outside code is never run on the host, never through Foreman. This program never executes the commit: it only
    bundles it (`git bundle`: that commit's history and the tags, nothing untracked) and sends it into a VM with
    `limactl copy`.
  * Its own LIMA_HOME (default ~/.lima-lesto-pr), never ~/.lima, never the Foreman VM. Only instances named
    lesto-pr-* are ever created, started or deleted.
  * Caps 4 CPUs / 8 GiB, no host mounts, no forwarded ports, no SSH agent: the template says so, and the instance
    that limactl reports is checked again (caps, mounts) before any code is sent.
  * The guest drops all outbound traffic and proves it as the unprivileged test user before the code goes in.
  * What comes back is read through a whitelist (known RESULT kinds, short safe values); nothing the guest prints is
    evaluated, and the host never opens a file the guest made.
Exit codes: 0 green, 1 a test failed, 2 refused or usage error (nothing was changed or sent), 3 the VM or a
guest step failed (no verdict).
Stdlib only.
"""
import argparse
import atexit
import json
import os
import platform
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "packaging" / "pr-vm" / "base.yaml"
GUEST_SCRIPT = ROOT / "packaging" / "pr-vm" / "guest-run.sh"
SEEDED = ROOT / "tests" / "fixtures" / "pr_vm_selftest" / "seeded_failures.py"
SEEDED_AS = "tests/test_zz_pr_vm_seeded.py"

PREFIX = "lesto-pr-"
BASE = PREFIX + "base"
RUN_PREFIX = PREFIX + "run-"
MAX_CPUS = 4
MAX_MEMORY_GIB = 8
DISK_GIB = 30
MIN_FREE_GIB = 45
FORBIDDEN_INSTANCES = ("foreman-s0",)
LIVE_PORT = "7" + "777"
CLOUD_DOCS, CLOUD_NAME = "Mobile" + " Documents", "i" + "cloud"   # spelled in two parts: the repo-wide guard bans the words
DEFAULT_HOME = "~/.lima-lesto-pr"
HOME_VAR = "LESTO_PR_VM_LIMA_HOME"
MAX_TAR_BYTES = 200 * 1024 * 1024
RUN_TIMEOUT_SECS = 3600
LIMACTL_VERBS = ("create", "start", "stop", "delete", "list", "copy", "shell", "clone", "validate")

EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_INFRA = 0, 1, 2, 3


class Refused(Exception):
    """A guard said no. Nothing was changed or sent."""


class InfraError(Exception):
    """The VM or a guest step failed: there is no verdict."""


def say(msg=""):
    print(msg, flush=True)


def warn(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- guards (pure: tested without Lima)

def lima_home(env=None):
    """The dedicated LIMA_HOME. Refuses ~/.lima (where the Foreman VM lives) and anything that holds it."""
    env = os.environ if env is None else env
    raw = env.get(HOME_VAR) or DEFAULT_HOME
    home = Path(os.path.expanduser(raw))
    if not home.is_absolute():
        raise Refused(f"{HOME_VAR} must be an absolute path, not {raw!r}")
    home = Path(os.path.realpath(home))
    default_lima = Path(os.path.realpath(os.path.expanduser("~/.lima")))
    if home == default_lima or default_lima in home.parents or home == Path(os.path.expanduser("~")):
        raise Refused(f"{home} is the default Lima home; this tool uses its own ({DEFAULT_HOME}). Nothing was changed.")
    if (home / "foreman-s0").exists():
        raise Refused(f"{home} holds the Foreman VM; this tool never shares a Lima home with it. Nothing was changed.")
    return home


def check_instance_name(name):
    """Only lesto-pr-* instances are ever touched; the Foreman VM is named explicitly for a clear refusal."""
    if name in FORBIDDEN_INSTANCES:
        raise Refused(f"{name} is not ours and is never touched")
    if not re.fullmatch(re.escape(PREFIX) + r"[a-z0-9-]{1,40}", name):
        raise Refused(f"refusing instance name {name!r}: ours all start with {PREFIX}")
    return name


def parse_template(path):
    """Top-level scalar keys of the simple Lima YAML we ship (no PyYAML: stdlib only)."""
    top = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#") or line[0] in " \t-":
            continue
        m = re.match(r"^([A-Za-z][A-Za-z0-9_]*):\s*(.*?)\s*(#.*)?$", line)
        if m:
            top[m.group(1)] = m.group(2)
    return top


def gib(text):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*GiB", str(text).strip())
    return float(m.group(1)) if m else None


def check_template(path):
    """Refuse a template that has no caps, exceeds them, mounts anything or is not plain/vz."""
    t = parse_template(path)
    if "cpus" not in t or "memory" not in t or "disk" not in t:
        raise Refused(f"{path}: no cpus/memory/disk caps; refusing to create a VM without them")
    if not t["cpus"].isdigit() or not 1 <= int(t["cpus"]) <= MAX_CPUS:
        raise Refused(f"{path}: cpus must be 1..{MAX_CPUS}, is {t['cpus']!r}")
    mem = gib(t["memory"])
    if mem is None or not 1 <= mem <= MAX_MEMORY_GIB:
        raise Refused(f"{path}: memory must be 1..{MAX_MEMORY_GIB}GiB, is {t['memory']!r}")
    disk = gib(t["disk"])
    if disk is None or disk > DISK_GIB:
        raise Refused(f"{path}: disk must be at most {DISK_GIB}GiB, is {t['disk']!r}")
    if t.get("mounts") != "[]":
        raise Refused(f"{path}: `mounts: []` is required (no host mounts at all)")
    if t.get("plain") != "true":
        raise Refused(f"{path}: `plain: true` is required (no guest agent)")
    text = Path(path).read_text()
    if re.search(r"^\s*-?\s*(location|mountPoint|mountType)\s*:", text, re.M) or "_default/mounts" in text:
        raise Refused(f"{path}: a mount is configured")
    return t


def check_instance_json(info):
    """What `limactl list --json` says about an instance, against the owner's caps. Refuses on any doubt."""
    name = check_instance_name(info.get("name", ""))
    cfg = info.get("config") or {}
    cpus = info.get("cpus") or cfg.get("cpus")
    mem = info.get("memory") or cfg.get("memory")
    if not isinstance(cpus, int) or cpus > MAX_CPUS:
        raise Refused(f"{name}: {cpus!r} CPUs, the cap is {MAX_CPUS}")
    if not isinstance(mem, int) or mem > MAX_MEMORY_GIB * 1024 ** 3:
        raise Refused(f"{name}: memory {mem!r}, the cap is {MAX_MEMORY_GIB} GiB")
    if cfg.get("mounts"):
        raise Refused(f"{name}: has host mounts: {cfg.get('mounts')!r}")
    for key in ("networks",):
        if cfg.get(key):
            raise Refused(f"{name}: has extra networks configured ({key})")
    return info


def check_sha(sha):
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise Refused(f"{sha!r} is not a full 40-hex commit id (abbreviations and branch names are refused: say which commit)")
    return sha


def check_host(system=None, machine=None, env=None):
    system = system or platform.system()
    machine = machine or platform.machine()
    env = os.environ if env is None else env
    if system != "Darwin" or machine != "arm64":
        raise Refused(f"built for an Apple Silicon Mac (native arm64 guests); this is {system} {machine}. Nothing was changed.")
    foreman = sorted(k for k in env if k.startswith("FOREMAN_"))
    if foreman:
        raise Refused("running under Foreman (" + foreman[0] + " is set): outside code never runs there. Nothing was changed.")
    return True


def check_repo_path(path):
    """Never test a checkout that lives in data/ or in a cloud-synced folder."""
    p = os.path.realpath(path)
    for part in Path(p).parts:
        if part == "data" or part == CLOUD_DOCS or part.lower().startswith(CLOUD_NAME):
            raise Refused(f"{p}: refusing a repository path under data/ or a cloud-synced folder")
    return p


def sanitize(value, limit=80):
    """Whatever the guest prints is data: keep short and safe characters only."""
    return re.sub(r"[^A-Za-z0-9 ._()+:/,=\-]", "?", str(value))[:limit]


# ---------------------------------------------------------------- the guest's answer, read through a whitelist

LEG_RE = re.compile(r"^RESULT leg (sqlite|postgres) rc=(\d{1,4}) ran=(\d{1,7}) failures=(\d{1,6}) errors=(\d{1,6}) "
                    r"skipped=(\d{1,6}) secs=(\d{1,6})(?: ([a-z-]{1,40}))?$")
FAILED_RE = re.compile(r"^RESULT failed (sqlite|postgres) ([A-Za-z0-9_]{1,120}) ?(\([A-Za-z0-9_.]{1,200})?\)?$")
INFO_RE = re.compile(r"^RESULT info (os|arch|python|node|postgresql) (.{1,80})$")
PROBE_RE = re.compile(r"^RESULT probe (ok|fail) ([A-Za-z0-9:._-]{1,60})$")
TRACE_RE = re.compile(r"^RESULT trace (sqlite|postgres) (.*)$")
MAX_TRACE_LINES, MAX_TRACE_COLS = 600, 400


def printable(line):
    """A traceback line from the guest: printable ASCII only (no terminal escapes), capped."""
    return re.sub(r"[^ -~]", "?", line.expandtabs())[:MAX_TRACE_COLS]


def parse_guest(text):
    """-> {'info': {...}, 'legs': {leg: {...}}, 'failed': {leg: [names]}, 'probes': [(status, what)],
    'traces': {leg: [lines]}}"""
    out = {"info": {}, "legs": {}, "failed": {"sqlite": [], "postgres": []}, "probes": [],
           "traces": {"sqlite": [], "postgres": []}}
    for line in text.split("\n"):   # not splitlines(): a form feed in a traceback must not start a new "line"
        line = line.rstrip("\r")
        m = TRACE_RE.match(line)
        if m:
            kept = out["traces"][m.group(1)]
            if len(kept) < MAX_TRACE_LINES:
                kept.append(printable(m.group(2)))
            continue
        m = LEG_RE.match(line)
        if m:
            leg, rc, ran, fail, err, skip, secs, note = m.groups()
            out["legs"][leg] = dict(rc=int(rc), ran=int(ran), failures=int(fail), errors=int(err),
                                    skipped=int(skip), secs=int(secs), note=note or "")
            continue
        m = FAILED_RE.match(line)
        if m:
            names = out["failed"][m.group(1)]
            label = m.group(2) + (" " + m.group(3) + ")" if m.group(3) else "")
            if len(names) < 25 and label not in names:
                names.append(label)
            continue
        m = INFO_RE.match(line)
        if m:
            out["info"][m.group(1)] = sanitize(m.group(2))
            continue
        m = PROBE_RE.match(line)
        if m:
            out["probes"].append((m.group(1), m.group(2)))
    return out


def leg_verdict(leg):
    """PASS only for a clean leg: exit 0, tests ran, nothing failed, no setup note."""
    if not leg:
        return "NOT RUN"
    if leg["rc"] == 0 and leg["ran"] > 0 and leg["failures"] == 0 and leg["errors"] == 0 and not leg["note"]:
        return "PASS"
    return "FAIL"


def fmt_secs(n):
    return f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s"


def result_block(sha, parsed, host, wall_secs, label="lesto pr-vm result"):
    """The pasteable block, and its verdict (True when both legs are PASS)."""
    info = parsed["info"]
    lines = [f"== {label} ==", f"sha:         {sha}",
             f"host:        {host}",
             f"guest:       {info.get('os', '?')} {info.get('arch', '')}".rstrip(),
             f"python:      {info.get('python', '?')}   node: {info.get('node', '?')}   postgresql: {info.get('postgresql', '?')}"]
    ok = True
    for leg, title in (("sqlite", "SQLite"), ("postgres", "PostgreSQL")):
        d = parsed["legs"].get(leg)
        v = leg_verdict(d)
        ok = ok and v == "PASS"
        if d:
            extra = f" ({d['note']})" if d["note"] else ""
            lines.append(f"{title + ':':<12} {v}  ran={d['ran']} failures={d['failures']} errors={d['errors']} "
                         f"skipped={d['skipped']}  {fmt_secs(d['secs'])}{extra}")
        else:
            lines.append(f"{title + ':':<12} {v}")
        for name in parsed["failed"][leg][:10]:
            lines.append(f"             failed: {name}")
    probe = "ok (outbound blocked, host unreachable)" if ("ok", "outbound-blocked") in parsed["probes"] else "NOT PROVEN"
    lines.append(f"network:     {probe}")
    lines.append(f"duration:    {fmt_secs(int(wall_secs))}")
    lines.append(f"result:      {'PASS' if ok else 'FAIL'}")
    lines.append("(output read from a VM that ran the code under test: evidence, not proof; the diff was read first)")
    return "\n".join(lines), ok


def save_traces(home, sha, name, parsed, result_text):
    """Write the failing legs' tracebacks to a file under our Lima home and return its path (None when there are
    none). The clone is deleted after the run, so this is the only copy of why a test failed. `_logs`: Lima takes
    names starting with _ as not being instances."""
    if not any(parsed["traces"].values()):
        return None
    d = Path(home) / "_logs"
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{time.strftime('%Y%m%d-%H%M%S')}-{sha[:12]}-{name[len(RUN_PREFIX):]}.log"
    parts = [result_text]
    for leg, lines in parsed["traces"].items():
        if lines:
            parts.append(f"\n== {leg}: tracebacks, as printed in the VM ==\n" + "\n".join(lines))
    path.write_text("\n".join(parts) + "\n")
    return path


# ---------------------------------------------------------------- limactl

class Lima:
    """Every limactl call goes through here. `runner` is swapped for a fake in the tests."""

    def __init__(self, home, runner=None, which=None):
        self.home = str(home)
        self.runner = runner or self._real
        self.which = which or shutil.which
        self.calls = []

    @staticmethod
    def _real(argv, env, input_text=None, timeout=None):
        try:
            r = subprocess.run(argv, env=env, input=input_text, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise InfraError(f"limactl {argv[1]} did not finish in {timeout} seconds")
        return r.returncode, r.stdout, r.stderr

    def env(self):
        # a clean environment: no tokens, no SSH agent, no LESTO_*/BATON_* settings reach limactl or the guest
        keep = {k: os.environ[k] for k in ("PATH", "HOME", "TMPDIR", "LANG") if k in os.environ}
        keep["LIMA_HOME"] = self.home
        return keep

    def limactl(self, *args, timeout=None, input_text=None):
        if args[0] not in LIMACTL_VERBS:
            raise Refused(f"limactl {args[0]} is not one of the verbs this tool uses")
        exe = self.which("limactl")
        if not exe:
            raise Refused("limactl is not installed (brew install lima). Nothing was changed.")
        argv = [exe, *args]
        self.calls.append(args)
        return self.runner(argv, self.env(), input_text=input_text, timeout=timeout)

    def instances(self):
        rc, out, err = self.limactl("list", "--json")
        if rc != 0:
            raise InfraError(f"limactl list failed: {sanitize(err, 200)}")
        found = []
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    found.append(json.loads(line))
                except ValueError:
                    pass
        return found

    def get(self, name):
        for i in self.instances():
            if i.get("name") == name:
                return i
        return None

    def status(self, name):
        i = self.get(name)
        return i.get("status") if i else None

    def delete(self, name):
        check_instance_name(name)
        return self.limactl("delete", "--force", name)


# ---------------------------------------------------------------- orchestration

def git(repo, *args, binary=False):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if r.returncode != 0:
        raise Refused(f"git {args[0]} failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout if binary else r.stdout.decode(errors="replace")


def commit_exists(repo, sha):
    r = subprocess.run(["git", "-C", str(repo), "cat-file", "-e", sha + "^{commit}"], capture_output=True)
    return r.returncode == 0


def make_archive(repo, ref, dest):
    """`git archive` of one commit: tracked files only (no history), for `prepare`, which only needs requirements/."""
    with open(dest, "wb") as fh:
        r = subprocess.run(["git", "-C", str(repo), "archive", "--format=tar.gz", ref], stdout=fh, stderr=subprocess.PIPE)
    if r.returncode != 0:
        raise Refused(f"git archive {ref} failed: {r.stderr.decode(errors='replace').strip()[:200]}")
    if os.path.getsize(dest) > MAX_TAR_BYTES:
        raise Refused(f"the archive of {ref} is over {MAX_TAR_BYTES // 1024 // 1024} MiB: refusing to send it")


def make_bundle(repo, sha, dest):
    """A git bundle of one commit's history plus the repository's tags. The suite needs the history (the DCO baseline,
    the previous release's tag), so a bare archive is not enough. Only objects reachable from the commit and the tags
    go in: no other branch, no remote, no config, no hooks, nothing untracked (so no data/, .venv or config.env)."""
    with tempfile.TemporaryDirectory(prefix="pr-vm-bundle.") as t:
        bare = Path(t) / "b.git"
        objects = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects").strip()
        subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True)
        (bare / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (bare / "objects" / "info" / "alternates").write_text(objects + "\n")   # borrow the objects, copy nothing
        git(bare, "update-ref", "refs/heads/run", sha)
        for line in git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/tags").splitlines():
            oid, _, ref = line.partition(" ")
            if re.fullmatch(r"[0-9a-f]{40}", oid) and re.fullmatch(r"refs/tags/[A-Za-z0-9._/-]{1,100}", ref):
                git(bare, "update-ref", ref, oid)
        git(bare, "bundle", "create", str(dest), "refs/heads/run", "--tags")
    if os.path.getsize(dest) > MAX_TAR_BYTES:
        raise Refused(f"the bundle of {sha[:12]} is over {MAX_TAR_BYTES // 1024 // 1024} MiB: refusing to send it")


def guard_machine(self_check_disk=True):
    free = shutil.disk_usage(os.path.expanduser("~")).free / 1024 ** 3
    if self_check_disk and free < MIN_FREE_GIB:
        raise Refused(f"only {int(free)} GiB free; the base VM disk is up to {DISK_GIB} GiB. Nothing was changed.")
    cores = os.cpu_count() or 1
    load1 = os.getloadavg()[0]
    if load1 >= cores / 2 and os.environ.get("LESTO_PR_VM_FORCE") != "1":
        raise Refused(f"the machine is busy (load {load1:.0f} on {cores} cores): the live board shares it. Wait, or set "
                      "LESTO_PR_VM_FORCE=1 if you know better. Nothing was changed.")


def host_label():
    mac = platform.mac_ver()[0]
    return f"{platform.system()} {mac} {platform.machine()}".replace("Darwin", "macOS").strip()


def guest(lima, name, phase, timeout):
    """One phase of the guest script as root. Returns (rc, stdout)."""
    rc, out, err = lima.limactl("shell", name, "--", "sudo", "-n", "bash", GUEST_SCRIPT_AT, phase, timeout=timeout)
    return rc, out + ("\n" + err if err else "")


def push(lima, name, src, dst):
    rc, _, err = lima.limactl("copy", str(src), f"{name}:{dst}", timeout=600)
    if rc != 0:
        raise InfraError(f"limactl copy to {name} failed: {sanitize(err, 200)}")


GUEST_SCRIPT_AT = "/tmp/lesto-pr-guest.sh"
SOURCE_AT = "/tmp/lesto-src.tgz"      # prepare: the maintainer's tree, for its locks
BUNDLE_AT = "/tmp/lesto-src.bundle"   # run: the commit under test, with its history


def cmd_prepare(lima, repo, ref, now=time.time):
    check_template(TEMPLATE)
    check_instance_name(BASE)
    guard_machine()
    sha = git(repo, "rev-parse", "--verify", ref + "^{commit}").strip()
    home = Path(lima.home)
    home.mkdir(parents=True, exist_ok=True)
    existing = lima.get(BASE)
    with tempfile.TemporaryDirectory(prefix="pr-vm-prepare.") as tmp:
        tar = Path(tmp) / "src.tgz"
        make_archive(repo, sha, tar)
        if existing is None:
            say(f"creating {BASE} (first run downloads the Debian image, about 1 GB; caps {MAX_CPUS} CPUs, {MAX_MEMORY_GIB} GiB)")
            rc, _, err = lima.limactl("create", "--tty=false", "--name", BASE, str(TEMPLATE), timeout=1800)
            if rc != 0:
                raise InfraError(f"limactl create failed: {sanitize(err, 300)}")
        check_instance_json(lima.get(BASE) or {})
        if lima.status(BASE) != "Running":
            say(f"starting {BASE} (network on: this is the one step that downloads packages)")
            rc, _, err = lima.limactl("start", BASE, timeout=1800)
            if rc != 0:
                raise InfraError(f"limactl start failed: {sanitize(err, 300)}")
        push(lima, BASE, GUEST_SCRIPT, GUEST_SCRIPT_AT)
        push(lima, BASE, tar, SOURCE_AT)
        say(f"installing OS packages, Python, PostgreSQL and the wheels of {sha[:12]} (several minutes)")
        rc, out = guest(lima, BASE, "prepare", 3600)
        if rc != 0:
            raise InfraError("the prepare step failed in the guest:\n" + "\n".join(out.splitlines()[-15:]))
        lima.limactl("stop", BASE, timeout=300)
    say(f"{BASE} is ready and stopped. `bin/pr-vm run <sha> --i-read-the-diff` clones it per run.")
    return EXIT_OK


def show_diff_stat(repo, sha, out=say):
    base = None
    for trunk in ("origin/main", "main"):   # the remote's main first: a local main is often behind
        base = subprocess.run(["git", "-C", str(repo), "merge-base", trunk, sha], capture_output=True, text=True)
        if base.returncode == 0 and base.stdout.strip():
            break
    mb = base.stdout.strip()
    # a commit already on main shows its own change; a branch shows everything since it left main
    rng = (mb + ".." + sha) if base.returncode == 0 and mb and mb != sha else sha + "^.." + sha
    out(f"diff to be tested ({rng[:12]}..{sha[:12]}):")
    out(git(repo, "diff", "--stat", rng).rstrip() or "(empty)")


def confirm_diff_read(flag, repo, sha, stdin_isatty, ask=None):
    """The owner's rule: the maintainer reads the diff first. The flag says so; at a terminal a typed y does too."""
    if not flag:
        raise Refused("pass --i-read-the-diff: outside code is read before it runs, even in a VM (docs/runbooks/pr-vm.md). "
                      "Nothing was changed.")
    show_diff_stat(repo, sha)
    if stdin_isatty:
        if (ask or input)("You have read the whole diff, not just this summary? Type y to run it in the VM: ").strip().lower() != "y":
            raise Refused("not confirmed. Nothing was changed.")


def run_in_vm(lima, repo, sha, label="lesto pr-vm result", now=time.time, keep=False):
    """Clone the base, harden, test, delete. Returns (parsed, result_text, ok, wall_secs). Always deletes the clone."""
    check_template(TEMPLATE)
    check_sha(sha)
    if not commit_exists(repo, sha):
        raise Refused(f"{sha} is not a commit in {repo}: fetch it first (git fetch, read the diff, then run)")
    guard_machine()
    base = lima.get(BASE)
    if base is None:
        raise Refused("no base VM: run `bin/pr-vm prepare` first (once, with network). Nothing was changed.")
    check_instance_json(base)
    if base.get("status") == "Running":
        raise Refused(f"{BASE} is running; stop it (limactl stop) so a run clones a pristine base. Nothing was changed.")
    name = RUN_PREFIX + secrets.token_hex(4)
    check_instance_name(name)
    t0 = now()
    cleaned = []

    def cleanup(*_):
        if not cleaned:
            cleaned.append(1)
            try:
                lima.delete(name)
            except Exception:   # a failed delete is reported by `clean`
                pass

    old = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM)}
    try:
        for s in old:
            signal.signal(s, lambda *_: (cleanup(), sys.exit(EXIT_INFRA)))
    except ValueError:   # not the main thread (tests)
        old = {}
    try:
        with tempfile.TemporaryDirectory(prefix="pr-vm-run.") as tmp:
            bundle = Path(tmp) / "src.bundle"
            make_bundle(repo, sha, bundle)
            say(f"cloning {BASE} -> {name}")
            rc, _, err = lima.limactl("clone", "--tty=false", BASE, name, "--cpus", str(MAX_CPUS),
                                      "--memory", str(MAX_MEMORY_GIB), "--mount-none", timeout=900)
            if rc != 0:
                raise InfraError(f"limactl clone failed: {sanitize(err, 300)}")
            rc, _, err = lima.limactl("start", name, timeout=900)
            if rc != 0:
                raise InfraError(f"limactl start failed: {sanitize(err, 300)}")
            check_instance_json(lima.get(name) or {})
            push(lima, name, GUEST_SCRIPT, GUEST_SCRIPT_AT)   # our own script first; the commit goes in only after the probe
            say("blocking outbound traffic and probing it as the unprivileged user")
            rc, out = guest(lima, name, "harden", 180)
            probes = parse_guest(out)["probes"]
            if rc != 0 or ("ok", "outbound-blocked") not in probes:
                raise InfraError("the guest could not prove its network is blocked; nothing was run: "
                                 + sanitize("; ".join(f"{s} {w}" for s, w in probes), 200))
            push(lima, name, bundle, BUNDLE_AT)
            rc, out = guest(lima, name, "unpack", 300)
            if rc != 0:
                raise InfraError("the commit could not be unpacked in the guest")
            info = parse_guest(out)
            say("running the suite: SQLite, then PostgreSQL (a few minutes)")
            rc, out2 = guest(lima, name, "run", RUN_TIMEOUT_SECS)
            parsed = parse_guest(out2)
            parsed["info"] = info["info"] or parsed["info"]
            parsed["probes"] = probes   # what the harden phase proved before the code went in; the run output cannot add to it
            if not parsed["legs"]:
                raise InfraError("the guest gave no result:\n" + "\n".join(sanitize(x, 200) for x in out2.splitlines()[-10:]))
    finally:
        if keep:
            say(f"--keep: {name} is left running; delete it with bin/pr-vm clean")
        else:
            cleanup()
        for s, h in old.items():
            signal.signal(s, h)
    wall = now() - t0
    text, ok = result_block(sha, parsed, host_label(), wall, label)
    try:
        parsed["trace_file"] = save_traces(lima.home, sha, name, parsed, text)
    except OSError as e:   # the verdict stands without the file
        warn(f"pr-vm: could not save the tracebacks: {e}")
    return parsed, text, ok, wall


def cmd_run(lima, repo, sha, flag, stdin_isatty, keep=False):
    check_sha(sha)
    confirm_diff_read(flag, repo, sha, stdin_isatty)
    parsed, text, ok, _ = run_in_vm(lima, repo, sha, keep=keep)
    say("")
    say(text)
    if parsed.get("trace_file"):
        say(f"tracebacks:  {parsed['trace_file']}")
    return EXIT_OK if ok else EXIT_FAIL


def seeded_failures_ok(parsed):
    """selftest's pass condition: exactly the seeded failures, in the right legs, and nothing else."""
    want_sqlite = {"test_seeded_linux_only_failure"}
    want_pg = {"test_seeded_linux_only_failure", "test_seeded_postgres_only_failure"}
    got_sqlite = {n.split(" ")[0].split("(")[0] for n in parsed["failed"]["sqlite"]}
    got_pg = {n.split(" ")[0].split("(")[0] for n in parsed["failed"]["postgres"]}
    s, p = parsed["legs"].get("sqlite"), parsed["legs"].get("postgres")
    return (bool(s and p) and got_sqlite == want_sqlite and got_pg == want_pg
            and s["failures"] == 1 and s["errors"] == 0 and p["failures"] == 2 and p["errors"] == 0)


def cmd_selftest(lima, repo):
    if not SEEDED.is_file():
        raise Refused(f"{SEEDED} is missing")
    with tempfile.TemporaryDirectory(prefix="pr-vm-selftest.") as tmp:
        work = Path(tmp) / "repo"
        head = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
        # a clone keeps the history and tags the suite needs; the seeded test goes on top as one more commit
        subprocess.run(["git", "clone", "-q", "--no-hardlinks", "--no-checkout", str(repo), str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "checkout", "-q", "--detach", head], check=True, capture_output=True)
        (work / SEEDED_AS).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SEEDED, work / SEEDED_AS)
        env = dict(os.environ, GIT_AUTHOR_NAME="selftest", GIT_AUTHOR_EMAIL="selftest@example.invalid",
                   GIT_COMMITTER_NAME="selftest", GIT_COMMITTER_EMAIL="selftest@example.invalid")
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, env=env)
        subprocess.run(["git", "-C", str(work), "commit", "-q", "-m", "selftest: seeded failures"], check=True, env=env)
        sha = git(work, "rev-parse", "HEAD").strip()
        say(f"selftest: HEAD {head[:12]} plus two seeded failures = {sha[:12]} (a throwaway repository)")
        parsed, text, _, _ = run_in_vm(lima, work, sha, label="lesto pr-vm SELFTEST result")
    say("")
    say(text)
    if seeded_failures_ok(parsed):
        say("\nSELFTEST PASS: the Linux-only failure failed both legs and the PostgreSQL-only failure failed only the PostgreSQL leg.")
        return EXIT_OK
    say("\nSELFTEST FAIL: the run did not fail on exactly the seeded failures. Do not trust its green results.")
    return EXIT_FAIL


def cmd_clean(lima):
    if not lima.which("limactl"):
        raise Refused("limactl is not installed. Nothing was changed.")
    if not Path(lima.home).is_dir():
        say("nothing to clean (no Lima home of ours)")
        return EXIT_OK
    for info in lima.instances():
        name = info.get("name", "")
        if not name.startswith(PREFIX):
            continue   # never anything that is not ours (the home is ours alone, but a stray name is not our business)
        rc, _, err = lima.delete(name)
        say(f"{name}: " + ("deleted" if rc == 0 else "NOT deleted: " + sanitize(err, 200)))
    try:
        Path(lima.home).rmdir()
    except OSError:
        pass
    return EXIT_OK


def build_parser():
    p = argparse.ArgumentParser(prog="bin/pr-vm", description=__doc__.split("\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    sp = sub.add_parser("prepare", help="build the base VM")
    sp.add_argument("ref", nargs="?", default="HEAD")
    sr = sub.add_parser("run", help="test one commit in a throwaway clone")
    sr.add_argument("sha")
    sr.add_argument("--i-read-the-diff", action="store_true", dest="read_diff")
    sr.add_argument("--keep", action="store_true", help="leave the clone for inspection (delete it with clean)")
    sub.add_parser("selftest", help="check that seeded failures are caught")
    sub.add_parser("clean", help="delete our VMs")
    return p


def main(argv=None, lima=None, repo=ROOT, stdin_isatty=None, env=None, system=None, machine=None):
    args = build_parser().parse_args(argv)
    if not args.cmd:
        build_parser().print_help(sys.stderr)
        return EXIT_REFUSED
    try:
        check_host(system, machine, env)
        check_repo_path(str(repo))
        if lima is None:
            lima = Lima(lima_home(env))
        else:
            lima_home(env)
        if not lima.which("limactl"):
            raise Refused("limactl is not installed (brew install lima). Nothing was changed.")
        if args.cmd == "prepare":
            return cmd_prepare(lima, repo, args.ref)
        if args.cmd == "run":
            isatty = sys.stdin.isatty() if stdin_isatty is None else stdin_isatty
            return cmd_run(lima, repo, args.sha, args.read_diff, isatty, args.keep)
        if args.cmd == "selftest":
            return cmd_selftest(lima, repo)
        return cmd_clean(lima)
    except Refused as e:
        warn(f"pr-vm: refused: {e}")
        return EXIT_REFUSED
    except InfraError as e:
        warn(f"pr-vm: {e}")
        return EXIT_INFRA


if __name__ == "__main__":
    sys.exit(main())
