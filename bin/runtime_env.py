"""The server's Python environment: the start-time check, bin/setup and bin/lock (TKT-136, ADR-0010 §7).

Stdlib only, and it must keep running on an old system python3 (3.9 is /usr/bin/python3 on macOS): bin/start
runs `check` with whatever interpreter it picked, before the server binds the port.

    python3 -I bin/runtime_env.py check     exit 0: start the server; exit 78: refuse (one line on stderr)
    python3 -I bin/runtime_env.py check --installing     the same check for bin/install-service, before it
                                                         writes anything (TKT-274); only the advice differs
    python3 -I bin/runtime_env.py setup [--postgres]     what bin/setup runs
    python3 -I bin/runtime_env.py lock                   what bin/lock runs (needs the network)

When does the check bite? requirements/server-imports.txt lists the third-party modules the server imports.
While it is empty (today: the server is still stdlib-only), the check always passes and the server runs on
whatever python bin/start picked, venv or not. The commit that first imports SQLAlchemy (TKT-68) adds
`sqlalchemy` there (tests/test_runtime_env.py fails until it does), and from then on a missing or incomplete
.venv stops bin/start with "run bin/setup" before anything binds the port.
"""
import hashlib
import importlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REQ = ROOT / "requirements"
VENV = ROOT / ".venv"
IMPORTS_FILE = REQ / "server-imports.txt"
STAMP = ".baton-setup.json"   # inside .venv: what bin/setup installed, from which lock files (name kept: existing venvs)
LOCKS = {"runtime": "runtime.lock", "postgres": "postgres.lock"}
REFUSE = 78                   # EX_CONFIG: bin/start turns this into exit 2 (systemd won't loop on it)
HINT = "run bin/setup in {root} (needs the network once), then bin/restart. See docs/runbooks/switch-to-venv.md"
INSTALL_HINT = "run bin/setup in {root} first (needs the network once), then bin/install-service again"


def say(msg, stream=None):
    print(msg, file=stream or sys.stdout, flush=True)


# ---------------------------------------------------------------------------------------------- check

def required_imports(path=None):
    """Module names from server-imports.txt, one per line; '#' starts a comment. Missing file: none."""
    try:
        text = Path(path or IMPORTS_FILE).read_text()
    except OSError:
        return []
    return [n for n in (line.split("#", 1)[0].strip() for line in text.splitlines()) if n]


def in_checkout_venv():
    """True when this interpreter is the checkout's .venv (not the system python, not some other venv)."""
    try:
        return VENV.is_dir() and Path(sys.prefix).resolve() == VENV.resolve()
    except OSError:
        return False


def lock_digest(names):
    out = {}
    for name in names:
        try:
            out[name] = hashlib.sha256((REQ / LOCKS[name]).read_bytes()).hexdigest()
        except OSError:
            out[name] = None
    return out


def read_stamp():
    try:
        return json.loads((VENV / STAMP).read_text())
    except (OSError, ValueError):
        return None


def venv_built_minor():
    """'3.13' from .venv/pyvenv.cfg: the Python the venv's packages were installed for (None if unknown)."""
    try:
        for line in (VENV / "pyvenv.cfg").read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and key.strip() in ("version_info", "version"):
                return ".".join(value.strip().split(".")[:2])
    except OSError:
        pass
    return None


def check(quiet=False, hint=HINT):
    """0 = go ahead; REFUSE = the server needs packages this interpreter can't import."""
    verb = "install the service" if hint is INSTALL_HINT else "start"
    needed = required_imports()
    running = f"{sys.version_info[0]}.{sys.version_info[1]}"
    stale_python = None
    if in_checkout_venv():
        built = venv_built_minor()
        if built and built != running:  # e.g. an unversioned python3 symlink after `brew upgrade python`
            stale_python = f".venv was built for python {built} but its interpreter is now {running}"
        stamp = read_stamp()
        if stamp and stamp.get("locks") != lock_digest(stamp.get("extras", ["runtime"])):
            say("lesto: warning: requirements/*.lock changed since bin/setup last ran; run bin/setup", sys.stderr)
    if not needed:
        if stale_python:
            say(f"lesto: warning: {stale_python}; run bin/setup", sys.stderr)
        return 0  # stdlib-only server: any python3 will do
    if not in_checkout_venv():
        # bin/start falls back to the system python3 when .venv/bin/python is gone or does not run
        # (a Homebrew/system Python upgrade removed the interpreter the venv points at).
        why = ".venv is missing" if not VENV.exists() else ".venv is not usable (its python is gone or broken)"
        say(f"lesto: cannot {verb}: the server needs {', '.join(needed)} but {why}; "
            + hint.format(root=ROOT), sys.stderr)
        return REFUSE
    if stale_python:
        say(f"lesto: cannot {verb}: {stale_python}; " + hint.format(root=ROOT), sys.stderr)
        return REFUSE
    missing = []
    for name in needed:
        try:
            importlib.import_module(name)
        except Exception as e:  # ImportError, or a broken compiled extension
            missing.append(f"{name} ({type(e).__name__}: {e})")
    if missing:
        say(f"lesto: cannot {verb}: .venv is incomplete, cannot import {'; '.join(missing)}; "
            + hint.format(root=ROOT), sys.stderr)
        return REFUSE
    if not quiet:
        say(f"lesto: python {sys.executable} ({'.'.join(map(str, sys.version_info[:3]))}), "
            f"server deps OK: {', '.join(needed)}")
    return 0


# ---------------------------------------------------------------------------------------------- setup

def lock_requirements(path):
    """`name==version` of each requirement line in a lock file (empty for an empty lock)."""
    try:
        text = path.read_text()
    except OSError:
        return []
    reqs = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith(("#", "--")):
            reqs.append(line.rstrip("\\").strip())
    return reqs


def venv_python():
    return VENV / "bin" / "python"


def venv_problem():
    """None if .venv/bin/python runs, is this venv, and is the minor version the venv was built for."""
    py = venv_python()
    if not os.access(py, os.X_OK):
        return "its python is missing (the interpreter it points at was removed, e.g. by a Python upgrade)"
    try:
        r = subprocess.run([str(py), "-I", "-c", "import sys; print(sys.prefix); print('%d.%d' % sys.version_info[:2])"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return f"its python does not run ({e})"
    out = r.stdout.split()
    if r.returncode != 0 or len(out) != 2 or Path(out[0]).resolve() != VENV.resolve():
        return "its python does not run as this venv"
    built = venv_built_minor()
    if built and built != out[1]:
        return f"it was built for python {built} but its interpreter is now {out[1]}"
    return None


def venv_has_pip():
    """True if .venv's python can import pip. A venv whose creation stopped at ensurepip has a python and no pip."""
    try:
        r = subprocess.run([str(venv_python()), "-I", "-c", "import pip"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def apt_advice():
    """What to type on Debian or Ubuntu. `apt update` first: a new cloud image has no package lists yet."""
    minor = f"{sys.version_info[0]}.{sys.version_info[1]}"
    return (f"sudo apt update && sudo apt install python3-venv (or python{minor}-venv), then run bin/setup again")


def ensurepip_missing():
    """True, after saying what to install, when this python cannot put pip into a venv. Debian and Ubuntu ship
    ensurepip in a separate package; without it venv makes a .venv that has no pip. Call it before anything is
    created or removed: the message says nothing was changed."""
    import importlib.util
    if importlib.util.find_spec("ensurepip") is not None:
        return False
    say(f"bin/setup: python {sys.version.split()[0]} at {sys.executable} has no ensurepip module, so it cannot "
        f"put pip into {VENV}. On Debian or Ubuntu install it with: {apt_advice()}. Nothing was changed.")
    return True


def build_venv():
    """Create .venv with pip, or add what is missing to an existing one (venv writes over it in place and removes
    nothing). True on success. On failure it says what to install and returns False; a .venv this call created
    itself is removed again, one that was already there is left as it was found."""
    if ensurepip_missing():
        return False
    import venv
    existed = os.path.lexists(VENV)
    try:
        # Over an existing venv, keep its kind of bin/python (venv cannot copy an interpreter onto its own symlink).
        venv.EnvBuilder(with_pip=True, symlinks=existed and venv_python().is_symlink()).create(str(VENV))
    except (Exception, SystemExit) as e:  # SystemExit: Debian's venv exits when ensurepip fails
        detail = getattr(e, "output", None) or getattr(e, "stderr", None) or e
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        if not existed and VENV.is_dir() and not VENV.is_symlink():
            shutil.rmtree(VENV)  # made by this call a moment ago: never a venv that worked
        say(f"bin/setup: python {sys.version.split()[0]} at {sys.executable} could not build {VENV} with pip "
            f"({type(e).__name__}: {str(detail).strip() or 'no detail'}). On Debian or Ubuntu this usually means "
            f"python3-venv is missing: {apt_advice()}.")
        return False
    return True


def setup(argv):
    want_postgres = "--postgres" in argv
    unknown = [a for a in argv if a != "--postgres"]
    if unknown:
        say("usage: bin/setup [--postgres] [--python PATH]")
        return 2
    if sys.version_info < (3, 10):
        say(f"bin/setup: python {sys.version.split()[0]} at {sys.executable} is too old; Lesto needs 3.10 or "
            "newer. Install one (e.g. brew install python) or pass --python PATH.")
        return 1
    if VENV.is_symlink() or (VENV.exists() and not VENV.is_dir()):
        say(f"bin/setup: {VENV} is not a directory; move it away and run bin/setup again")
        return 1
    stamp = read_stamp() if VENV.is_dir() else None
    extras = ["runtime"]
    if want_postgres or (stamp and "postgres" in stamp.get("extras", [])):
        if not want_postgres:
            say("keeping the postgres extra installed by an earlier bin/setup --postgres")
        extras.append("postgres")
    base = os.path.realpath(sys.executable)
    minor = f"{sys.version_info[0]}.{sys.version_info[1]}"
    # Compared field by field: a patch upgrade (3.13.1 -> 3.13.2) keeps the venv; a minor one rebuilds it.
    want = {"python_minor": minor, "extras": extras, "locks": lock_digest(extras)}
    if any(v is None for v in want["locks"].values()):
        say(f"bin/setup: missing lock file(s) in {REQ}: " + ", ".join(LOCKS[k] for k, v in want["locks"].items()
                                                                     if v is None))
        return 1

    if VENV.is_dir():
        problem = venv_problem()
        if problem is None and venv_built_minor() not in (None, minor):
            problem = f"it was built for python {venv_built_minor()}, and bin/setup now runs {minor}"
        if problem:
            say(f"{VENV} is not usable: {problem}.")
            if ensurepip_missing():  # it could not be rebuilt: keep what is there (TKT-276)
                return 1
            say("Recreating it.")
            shutil.rmtree(VENV)
            stamp = None
    current = {k: stamp.get(k) for k in want} if stamp else None
    if VENV.is_dir() and current == want:
        say(f"{VENV} is up to date (python {minor}, {' + '.join(extras)}): nothing to do")
        return 0

    if not VENV.is_dir():
        say(f"creating {VENV} with python {sys.version.split()[0]} ({base})")
        if not build_venv():
            return 1
    elif not venv_has_pip():
        # TKT-276: left by a bin/setup that stopped at ensurepip (python3-venv missing). Completed in place.
        say(f"{VENV} has no pip (an earlier bin/setup stopped before installing it): completing it")
        if not build_venv():
            return 1
    else:
        say(f"updating {VENV} (the lock files changed or the last bin/setup did not finish)")

    files = [REQ / LOCKS[k] for k in extras]
    reqs = [r for f in files for r in lock_requirements(f)]
    if reqs:
        cmd = [str(venv_python()), "-m", "pip", "install", "--require-hashes", "--no-input",
               "--disable-pip-version-check"]
        for f in files:
            cmd += ["-r", str(f)]
        say("installing from " + ", ".join(str(f.relative_to(ROOT)) for f in files) + " (hash-checked):")
        r = subprocess.run(cmd)
        if r.returncode != 0:
            say(f"bin/setup: pip failed (exit {r.returncode}); {VENV} is left incomplete and bin/start will refuse "
                "to run a server that needs it. Fix the cause (network?) and run bin/setup again.")
            return 1
    else:
        say("the lock files list no packages: nothing to install")
    record = dict(want, python=base, version=sys.version.split()[0])
    (VENV / STAMP).write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    say(f"done: {VENV} (python {record['version']}, {' + '.join(extras)}, {len(reqs)} locked requirement line(s))")
    for r in reqs:
        say(f"  {r}")
    return 0


# ---------------------------------------------------------------------------------------------- lock

def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[([A-Za-z0-9,._ -]+)\])?==([A-Za-z0-9.+!-]+)\s*(?:;\s*(.+))?$")


def parse_in(text):
    """(pins, directives) from a .in file. pins: dicts name/extras/version/marker; directives: base, skip."""
    pins, base, skip = [], [], set()
    for raw in text.splitlines():
        line = raw.strip()
        m = re.match(r"#\s*(base|skip):\s*(\S+)", line)
        if m:
            (base.append(m.group(2)) if m.group(1) == "base" else skip.add(norm(m.group(2))))
            continue
        line = line.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        m = PIN.match(line)
        if not m:
            raise ValueError(f"not an exact pin (name==version [; marker]): {raw!r}")
        extras = [e.strip() for e in (m.group(2) or "").split(",") if e.strip()]
        pins.append({"name": m.group(1), "extras": extras, "version": m.group(3), "marker": m.group(4)})
    return pins, {"base": base, "skip": skip}


def pypi_release(name, version):
    import urllib.request
    url = f"https://pypi.org/pypi/{name}/{version}/json"
    with urllib.request.urlopen(url, timeout=60) as r:
        return json.load(r)


def requirement_names(requires_dist, extras):
    """Names a package needs, given the extras requested for it (markers other than extra are kept)."""
    out = []
    for r in requires_dist or []:
        m = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9._-]*)", r)
        if not m:
            continue
        em = re.search(r"""extra\s*==\s*['"]([^'"]+)['"]""", r)
        if em and norm(em.group(1)) not in {norm(e) for e in extras}:
            continue
        out.append((norm(m.group(1)), r))
    return out


def render_lock(in_name, in_text, fetch):
    """The lock file text for one .in file. fetch(name, version) -> PyPI JSON for that release."""
    pins, d = parse_in(in_text)
    pinned = {norm(p["name"]) for p in pins}
    for b in d["base"]:
        pinned |= {norm(p["name"]) for p in parse_in((REQ / b).read_text())[0]}
    lines = [f"# Generated by bin/lock from requirements/{in_name} "
             f"(sha256 {hashlib.sha256(in_text.encode()).hexdigest()}).",
             "# Do not edit: change the .in file and run bin/lock. Installed by bin/setup with pip --require-hashes."]
    if d["base"]:
        lines.append("# Installed together with: " + ", ".join(b.replace(".in", ".lock") for b in d["base"]))
    problems = []
    for p in sorted(pins, key=lambda p: norm(p["name"])):
        rel = fetch(p["name"], p["version"])
        info = rel["info"]
        for dep, spec in requirement_names(info.get("requires_dist"), p["extras"]):
            if dep not in pinned and dep not in d["skip"]:
                problems.append(f"{p['name']} {p['version']} needs {spec!r}: pin it or add '# skip: {dep}'")
        hashes = sorted({f["digests"]["sha256"] for f in rel.get("urls", [])})
        if not hashes:
            problems.append(f"{p['name']} {p['version']}: no files on PyPI")
        lic = info.get("license_expression") or ((info.get("license") or "").strip().splitlines() or ["?"])[0]
        req = p["name"] + (f"[{','.join(p['extras'])}]" if p["extras"] else "") + "==" + p["version"]
        if p["marker"]:
            req += f" ; {p['marker']}"
        lines.append(f"# {norm(p['name'])} {p['version']}: licence {lic[:60] or '?'}, requires-python "
                     f"{info.get('requires_python') or 'any'}")
        lines.append(req + " \\")
        lines += [f"    --hash=sha256:{h}" + (" \\" if i < len(hashes) - 1 else "") for i, h in enumerate(hashes)]
    if problems:
        raise ValueError("\n".join(problems))
    return "\n".join(lines) + "\n"


def lock(argv, fetch=pypi_release):
    for in_file in sorted(REQ.glob("*.in")):
        out = in_file.with_suffix(".lock")
        text = render_lock(in_file.name, in_file.read_text(), fetch)
        old = out.read_text() if out.exists() else None
        out.write_text(text)
        say(f"{out.relative_to(ROOT)}: {'unchanged' if old == text else 'written'}")
    return 0


def main(argv):
    cmd, rest = (argv[0], argv[1:]) if argv else ("", [])
    if cmd == "check":
        return check(quiet="--quiet" in rest, hint=INSTALL_HINT if "--installing" in rest else HINT)
    if cmd == "setup":
        return setup(rest)
    if cmd == "lock":
        try:
            return lock(rest)
        except ValueError as e:
            say(f"bin/lock: {e}", sys.stderr)
            return 1
    say("usage: runtime_env.py check [--quiet] [--installing] | setup [--postgres] | lock", sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
