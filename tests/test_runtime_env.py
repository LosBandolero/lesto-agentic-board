"""The server's Python environment (TKT-136): lock files, bin/setup, and bin/start's start-time check.

Nothing here touches the network: bin/setup runs on empty lock files with PIP_NO_INDEX set, and the
lock generator is fed fake PyPI metadata. bin/start runs from a throwaway "checkout" (temp dir) with a fake
server.py, except one test that starts the real server on a temp DB and a random port.
"""
import ast
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock
from pathlib import Path

from harness import ROOT, assert_safe, clean_env, free_port

REQ = ROOT / "requirements"


def load_runtime_env():
    loader = importlib.machinery.SourceFileLoader("runtime_env_under_test", str(ROOT / "bin" / "runtime_env.py"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


renv = load_runtime_env()

FAKE_SERVER = """import json, sys
from pathlib import Path
Path("ran.json").write_text(json.dumps({"prefix": sys.prefix, "executable": sys.executable}))
"""
FAKE_DEP = "baton_tkt136_fake_dep"


class Checkout(unittest.TestCase):
    """A temp dir laid out like a checkout: bin/start, bin/setup, bin/runtime_env.py, requirements/."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = self.tmp / "checkout"
        (self.repo / "bin").mkdir(parents=True)
        (self.repo / "requirements").mkdir()
        for name in ("start", "setup", "runtime_env.py"):
            shutil.copy2(ROOT / "bin" / name, self.repo / "bin" / name)
        (self.repo / "server.py").write_text(FAKE_SERVER)
        self.imports("")

    def imports(self, *names):
        (self.repo / "requirements" / "server-imports.txt").write_text("# test\n" + "\n".join(names) + "\n")

    def run_start(self, delay="0", **env):
        e = clean_env(BATON_START_FAIL_DELAY=delay, **env)
        return subprocess.run([str(self.repo / "bin" / "start")], cwd=self.tmp, env=e, capture_output=True,
                              text=True, timeout=60, stdin=subprocess.DEVNULL)

    def ran(self):
        p = self.repo / "ran.json"
        return json.loads(p.read_text()) if p.exists() else None

    def make_venv(self, with_dep=False):
        venv = self.repo / ".venv"
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, timeout=120)
        if with_dep:
            purelib = subprocess.run([str(venv / "bin" / "python"), "-c",
                                      "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                                     capture_output=True, text=True, check=True).stdout.strip()
            Path(purelib, FAKE_DEP + ".py").write_text("OK = True\n")
        return venv


class StartCheck(Checkout):
    def test_no_deps_required_runs_on_system_python_without_a_venv(self):
        # Today's live MacBook: no .venv, empty server-imports.txt. bin/start must keep working.
        r = self.run_start()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stderr, "")
        ran = self.ran()
        self.assertIsNotNone(ran)
        self.assertNotIn(".venv", ran["prefix"])

    def test_deps_required_and_no_venv_refuses_before_the_server_runs(self):
        self.imports(FAKE_DEP)
        r = self.run_start()
        self.assertEqual(r.returncode, 2)
        self.assertIsNone(self.ran(), "server.py must not run (it would bind the port)")
        lines = [ln for ln in r.stderr.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, r.stderr)
        self.assertIn("cannot start", lines[0])
        self.assertIn(".venv is missing", lines[0])
        self.assertIn("run bin/setup", lines[0])

    def test_refusal_waits_before_exiting_so_launchd_does_not_spin(self):
        self.imports(FAKE_DEP)
        t = time.monotonic()
        r = self.run_start(delay="1")
        self.assertEqual(r.returncode, 2)
        self.assertGreaterEqual(time.monotonic() - t, 1.0)

    def test_incomplete_venv_refuses(self):
        self.make_venv(with_dep=False)
        self.imports(FAKE_DEP)
        r = self.run_start()
        self.assertEqual(r.returncode, 2)
        self.assertIsNone(self.ran())
        self.assertIn(".venv is incomplete", r.stderr)
        self.assertIn(FAKE_DEP, r.stderr)

    def test_complete_venv_runs_the_server_on_the_venv_python(self):
        venv = self.make_venv(with_dep=True)
        self.imports(FAKE_DEP)
        r = self.run_start()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Path(self.ran()["prefix"]).resolve(), venv.resolve())

    def test_venv_is_used_even_when_no_deps_are_required(self):
        venv = self.make_venv()
        r = self.run_start()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Path(self.ran()["prefix"]).resolve(), venv.resolve())

    def break_venv_python(self):
        """What a Homebrew upgrade does: the interpreter .venv/bin/python points at is gone."""
        venv = self.make_venv(with_dep=True)
        for name in ("python", "python3"):
            p = venv / "bin" / name
            if p.exists() or p.is_symlink():
                p.unlink()
            p.symlink_to(self.tmp / "gone" / "python3.99")

    def test_broken_venv_falls_back_to_system_python_while_no_deps_are_required(self):
        self.break_venv_python()
        r = self.run_start()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("does not run", r.stderr)
        self.assertNotIn(".venv", self.ran()["prefix"])

    def test_broken_venv_refuses_once_deps_are_required(self):
        self.break_venv_python()
        self.imports(FAKE_DEP)
        r = self.run_start()
        self.assertEqual(r.returncode, 2)
        self.assertIsNone(self.ran())
        self.assertIn(".venv is not usable", r.stderr)
        self.assertIn("run bin/setup", r.stderr)

    def test_venv_built_for_another_python_minor_version(self):
        venv = self.make_venv(with_dep=True)
        cfg = venv / "pyvenv.cfg"
        cfg.write_text("".join(("version = 3.1.0\n" if ln.startswith(("version", "version_info")) else ln + "\n")
                               for ln in cfg.read_text().splitlines()))
        r = self.run_start()  # stdlib-only server: a warning, still runs
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("built for python 3.1", r.stderr)
        (self.repo / "ran.json").unlink()
        self.imports(FAKE_DEP)
        r = self.run_start()
        self.assertEqual(r.returncode, 2)
        self.assertIsNone(self.ran())
        self.assertIn("built for python 3.1", r.stderr)

    def test_a_crashing_check_does_not_take_the_server_down(self):
        (self.repo / "bin" / "runtime_env.py").write_text("raise SystemExit(1)\n")
        r = self.run_start()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("starting anyway", r.stderr)
        self.assertIsNotNone(self.ran())


class StartRealServer(Checkout):
    """The real server.py with the real server-imports.txt (SQLAlchemy and Alembic since TKT-68)."""

    def setUp(self):
        super().setUp()
        shutil.copy2(ROOT / "server.py", self.repo / "server.py")
        shutil.copy2(ROOT / "VERSION", self.repo / "VERSION")
        shutil.copy2(REQ / "server-imports.txt", self.repo / "requirements" / "server-imports.txt")
        shutil.copytree(ROOT / "lesto", self.repo / "lesto", ignore=shutil.ignore_patterns("__pycache__"))
        (self.repo / "static").mkdir()
        (self.repo / "docs" / "api").mkdir(parents=True)  # the v1 reference the server serves and validates with
        shutil.copy2(ROOT / "docs" / "api" / "openapi-v1.json", self.repo / "docs" / "api" / "openapi-v1.json")

    def test_without_a_venv_bin_start_refuses_before_the_bind(self):
        port = free_port()
        r = self.run_start(BATON_HOST="127.0.0.1", BATON_PORT=port, BATON_DB=self.tmp / "data" / "lesto.db")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("bin/setup", r.stderr)
        self.assertFalse((self.tmp / "data").exists(), "nothing may touch the data dir")

    def test_bin_start_serves_the_board_from_the_venv(self):
        venv = ROOT / ".venv" / "bin" / "python"
        if not (venv.exists() and renv.in_checkout_venv()):
            self.skipTest("needs this checkout's .venv (bin/setup)")
        (self.repo / ".venv").symlink_to(ROOT / ".venv")  # resolves to the real venv, as bin/start checks
        port = free_port()
        env = clean_env(BATON_START_FAIL_DELAY="0", BATON_HOST="127.0.0.1", BATON_PORT=port,
                        BATON_DB=self.tmp / "data" / "baton.db")
        log = open(self.tmp / "server.log", "w")
        proc = subprocess.Popen([str(self.repo / "bin" / "start")], cwd=self.tmp, env=env, stdout=log,
                                stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        try:
            deadline = time.time() + 20
            while time.time() < deadline:
                self.assertIsNone(proc.poll(), (self.tmp / "server.log").read_text())
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                        self.assertTrue(json.load(r)["ok"])
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                self.fail("server did not become healthy:\n" + (self.tmp / "server.log").read_text())
        finally:
            proc.terminate()
            proc.wait(timeout=15)
            log.close()


class Setup(Checkout):
    def setUp(self):
        super().setUp()
        for name in ("runtime.lock", "postgres.lock"):
            (self.repo / "requirements" / name).write_text("# empty lock for an offline test\n")

    def run_setup(self, *args):
        env = clean_env(PIP_NO_INDEX="1", PIP_CONFIG_FILE=os.devnull, BATON_SETUP_PYTHON=sys.executable)
        return subprocess.run([str(self.repo / "bin" / "setup"), *args], cwd=self.tmp, env=env,
                              capture_output=True, text=True, timeout=300)

    def test_idempotent_offline(self):
        r = self.run_setup()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("creating", r.stdout)
        self.assertIn("nothing to install", r.stdout)
        venv = self.repo / ".venv"
        self.assertTrue(os.access(venv / "bin" / "python", os.X_OK))
        stamp = json.loads((venv / ".baton-setup.json").read_text())
        self.assertEqual(stamp["extras"], ["runtime"])
        before = (venv / ".baton-setup.json").stat().st_mtime_ns

        r = self.run_setup()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("up to date", r.stdout)
        self.assertNotIn("creating", r.stdout)
        self.assertEqual((venv / ".baton-setup.json").stat().st_mtime_ns, before)

        # --postgres adds the extra, and it stays on later runs
        r = self.run_setup("--postgres")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("updating", r.stdout)
        r = self.run_setup()
        self.assertIn("keeping the postgres extra", r.stdout)
        self.assertIn("up to date", r.stdout)

        # A changed lock means the venv is updated, not rebuilt
        (self.repo / "requirements" / "runtime.lock").write_text("# empty lock, edited\n")
        r = self.run_setup()
        self.assertIn("updating", r.stdout)

        # A Python upgrade that removed the venv's interpreter: rebuilt from scratch
        py = venv / "bin" / "python"
        py.unlink()
        py.symlink_to(self.tmp / "gone" / "python3.99")
        r = self.run_setup()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("not usable", r.stdout)
        self.assertIn("creating", r.stdout)
        self.assertTrue(os.access(py, os.X_OK))

    def has_pip(self):
        return subprocess.run([str(self.repo / ".venv" / "bin" / "python"), "-I", "-c", "import pip"],
                              capture_output=True, timeout=60).returncode == 0

    def test_a_venv_left_without_pip_is_completed_in_place(self):
        """TKT-276: the first bin/setup on an Ubuntu without python3-venv leaves a .venv that has a python and no
        pip. The next run adds pip to it and goes on; it does not need the user to delete the folder."""
        venv = self.make_venv(with_dep=True)  # python3 -m venv --without-pip: what the failed first run leaves
        (venv / "mine.txt").write_text("kept")
        self.assertFalse(self.has_pip())
        r = self.run_setup()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("has no pip", r.stdout)
        self.assertNotIn("Recreating", r.stdout)
        self.assertTrue(self.has_pip())
        self.assertTrue((venv / ".baton-setup.json").exists())
        self.assertEqual((venv / "mine.txt").read_text(), "kept")  # completed in place: nothing was removed
        dep = subprocess.run([str(venv / "bin" / "python"), "-c", f"import {FAKE_DEP}"], capture_output=True)
        self.assertEqual(dep.returncode, 0, dep.stderr)
        r = self.run_setup()
        self.assertIn("up to date", r.stdout)

    def test_a_working_venv_is_updated_not_rebuilt(self):
        """TKT-276: a venv with pip that bin/setup did not finish (no stamp) keeps everything in it."""
        self.assertEqual(self.run_setup().returncode, 0)
        venv = self.repo / ".venv"
        (venv / ".baton-setup.json").unlink()
        (venv / "mine.txt").write_text("kept")
        r = self.run_setup()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("updating", r.stdout)
        self.assertNotIn("has no pip", r.stdout)
        self.assertEqual((venv / "mine.txt").read_text(), "kept")

    def test_a_symlinked_venv_is_refused_and_its_target_untouched(self):
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "mine.txt").write_text("kept")
        (self.repo / ".venv").symlink_to(elsewhere)
        r = self.run_setup()
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a directory", r.stdout)
        self.assertEqual(sorted(p.name for p in elsewhere.iterdir()), ["mine.txt"])

    def test_missing_lock_and_bad_args(self):
        (self.repo / "requirements" / "runtime.lock").unlink()
        r = self.run_setup()
        self.assertEqual(r.returncode, 1)
        self.assertIn("missing lock file", r.stdout)
        self.assertFalse((self.repo / ".venv").exists())
        r = self.run_setup("--bogus")
        self.assertEqual(r.returncode, 2)
        self.assertIn("usage", r.stdout)


class SetupWithoutEnsurepip(unittest.TestCase):
    """TKT-276: bin/setup's own code, in this process, on a python that cannot give a venv its pip (Debian and
    Ubuntu without python3-venv). The module's paths point at a temp dir; nothing is installed."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="baton-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = load_runtime_env()
        self.env.ROOT = self.tmp
        self.env.REQ = self.tmp / "requirements"
        self.env.VENV = self.tmp / ".venv"
        self.env.REQ.mkdir()
        for name in ("runtime.lock", "postgres.lock"):
            (self.env.REQ / name).write_text("# empty lock for an offline test\n")

    def setup(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.env.setup([])
        return code, out.getvalue()

    def no_ensurepip(self):
        real = importlib.util.find_spec
        return mock.patch("importlib.util.find_spec", lambda name, *a: None if name == "ensurepip" else real(name, *a))

    def pipless_venv(self):
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.env.VENV)], check=True, timeout=120)
        (self.env.VENV / "mine.txt").write_text("kept")
        return sorted(p.name for p in self.env.VENV.iterdir())

    def test_first_run_says_what_to_install_and_leaves_no_venv(self):
        with self.no_ensurepip():
            code, out = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("sudo apt update && sudo apt install python3-venv", out)
        self.assertIn(f"python{sys.version_info[0]}.{sys.version_info[1]}-venv", out)
        self.assertIn("run bin/setup again", out)
        self.assertFalse(self.env.VENV.exists())

    def test_a_pipless_venv_is_left_alone_while_ensurepip_is_still_missing(self):
        before = self.pipless_venv()
        with self.no_ensurepip():
            code, out = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("has no pip", out)
        self.assertIn("sudo apt install python3-venv", out)
        self.assertEqual(sorted(p.name for p in self.env.VENV.iterdir()), before)

    def test_an_unusable_venv_is_not_removed_when_it_cannot_be_rebuilt(self):
        """QA on TKT-276: a .venv whose interpreter is gone, or that was built for another python, used to be
        removed before the ensurepip check, under a message that said nothing was changed."""
        def gone():
            py = self.env.VENV / "bin" / "python"
            py.unlink()
            py.symlink_to(self.tmp / "gone" / "python3.99")

        def other_minor():
            cfg = self.env.VENV / "pyvenv.cfg"
            cfg.write_text(re.sub(r"(?m)^(version(?:_info)?\s*=\s*)\d+\.\d+", r"\g<1>3.99", cfg.read_text()))

        for breakage in (gone, other_minor):
            with self.subTest(breakage=breakage.__name__):
                shutil.rmtree(self.env.VENV, True)
                self.pipless_venv()
                breakage()
                before = sorted(str(p.relative_to(self.env.VENV)) for p in self.env.VENV.rglob("*"))
                with self.no_ensurepip():
                    code, out = self.setup()
                self.assertEqual(code, 1)
                self.assertIn("is not usable", out)
                self.assertNotIn("Recreating", out)
                self.assertIn("Nothing was changed", out)
                self.assertEqual(sorted(str(p.relative_to(self.env.VENV)) for p in self.env.VENV.rglob("*")), before)
                self.assertEqual((self.env.VENV / "mine.txt").read_text(), "kept")
                code, out = self.setup()  # with ensurepip it is rebuilt, as before
                self.assertEqual(code, 0, out)
                self.assertIn("Recreating it.", out)

    def test_the_advice_works_on_a_new_cloud_image(self):
        with self.no_ensurepip():
            code, out = self.setup()
        self.assertIn("sudo apt update && sudo apt install python3-venv", out)

    def half_built(self, error):
        def create(builder, env_dir):  # what venv does when ensurepip fails: the folder and python, then the error
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(env_dir)], check=True, timeout=120)
            raise error
        return mock.patch("venv.EnvBuilder.create", create)

    def test_a_venv_that_fails_while_being_created_is_not_left_behind(self):
        for error in (SystemExit(1), subprocess.CalledProcessError(1, ["python", "-m", "ensurepip"], output=b"boom")):
            with self.subTest(error=type(error).__name__), self.half_built(error):
                code, out = self.setup()
                self.assertEqual(code, 1)
                self.assertIn("python3-venv", out)
                self.assertIn(type(error).__name__, out)
                self.assertFalse(self.env.VENV.exists())  # the next run starts clean

    def test_a_failed_repair_keeps_the_venv_that_was_there(self):
        before = self.pipless_venv()
        with self.half_built(SystemExit(1)):
            code, out = self.setup()
        self.assertEqual(code, 1)
        self.assertEqual(sorted(p.name for p in self.env.VENV.iterdir()), before)
        self.assertEqual((self.env.VENV / "mine.txt").read_text(), "kept")


class LockFiles(unittest.TestCase):
    """The committed locks match their .in files: nobody edited a pin without running bin/lock."""

    def test_locks_are_current_and_complete(self):
        ins = sorted(REQ.glob("*.in"))
        self.assertEqual([p.name for p in ins], ["build.in", "postgres.in", "runtime.in"])
        for in_file in ins:
            with self.subTest(in_file.name):
                lock = in_file.with_suffix(".lock").read_text()
                digest = hashlib.sha256(in_file.read_bytes()).hexdigest()
                self.assertIn(f"from requirements/{in_file.name} (sha256 {digest})", lock,
                              f"{in_file.name} changed: run bin/lock")
                pins, _ = renv.parse_in(in_file.read_text())
                reqs = renv.lock_requirements(in_file.with_suffix(".lock"))
                want = sorted((p["name"] + (f"[{','.join(p['extras'])}]" if p["extras"] else "") + "=="
                               + p["version"] + (f" ; {p['marker']}" if p["marker"] else "")) for p in pins)
                self.assertEqual(sorted(r for r in reqs if not r.startswith("--hash")), want)
                blocks = [b for b in lock.split("\n# ") if ": licence " in b.splitlines()[0]]
                self.assertEqual(len(blocks), len(pins))
                for b in blocks:
                    self.assertIn("--hash=sha256:", b, b.splitlines()[0])
        self.assertEqual(renv.LOCKS, {"runtime": "runtime.lock", "postgres": "postgres.lock"})

    def test_render_lock_is_deterministic_and_checks_dependencies(self):
        def fetch(name, version):
            deps = {"top": ["dep>=1", "other; extra == \"x\"", "winonly; sys_platform == 'win32'"],
                    "dep": []}[name]
            files = [{"digests": {"sha256": h}} for h in ("bb" * 32, "aa" * 32)]
            return {"info": {"requires_dist": deps, "license_expression": "MIT", "requires_python": ">=3.10"},
                    "urls": files}

        text = "top==1.0\ndep==2.0 ; python_version < '4'\n# skip: winonly\n"
        out = renv.render_lock("t.in", text, fetch)
        self.assertEqual(out, renv.render_lock("t.in", text, fetch))
        self.assertLess(out.index("dep==2.0 ; python_version < '4' \\"), out.index("top==1.0 \\"))
        self.assertLess(out.index("aa" * 32), out.index("bb" * 32))
        with self.assertRaisesRegex(ValueError, "winonly"):
            renv.render_lock("t.in", "top==1.0\ndep==2.0\n", fetch)
        with self.assertRaisesRegex(ValueError, "other"):
            renv.render_lock("t.in", "top[x]==1.0\ndep==2.0\n# skip: winonly\n", fetch)
        with self.assertRaisesRegex(ValueError, "exact pin"):
            renv.parse_in("top>=1.0\n")


def third_party_imports(path, module_level_only):
    """Top-level names of absolute imports in a Python file that aren't stdlib."""
    tree = ast.parse(Path(path).read_text(), str(path))
    nodes = []
    if module_level_only:
        stack = list(tree.body)
        while stack:  # module level, including inside top-level if/try blocks, not inside defs
            n = stack.pop()
            if isinstance(n, (ast.Import, ast.ImportFrom)):
                nodes.append(n)
            elif isinstance(n, (ast.If, ast.Try, ast.With)):
                for field in ("body", "orelse", "finalbody", "handlers"):
                    stack.extend(getattr(n, field, []) or [])
            elif isinstance(n, ast.ExceptHandler):
                stack.extend(n.body)
    else:
        nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    names = set()
    for n in nodes:
        if isinstance(n, ast.Import):
            names |= {a.name.split(".")[0] for a in n.names}
        elif n.level == 0 and n.module:
            names.add(n.module.split(".")[0])
    return {m for m in names if m not in sys.stdlib_module_names}


class ImportHygiene(unittest.TestCase):
    def test_clients_and_the_start_check_are_stdlib_only(self):
        # They run on the system python3 (no .venv): CLI, MCP server, and the check bin/start runs.
        for rel in ("bin/baton", "bin/tk", "mcp_server.py", "bin/runtime_env.py"):
            with self.subTest(rel):
                self.assertEqual(third_party_imports(ROOT / rel, module_level_only=False), set())

    def test_server_third_party_imports_are_declared(self):
        """Every third-party module the server imports at load time is in server-imports.txt, so bin/start
        refuses (with "run bin/setup") instead of the server crash-looping on an ImportError."""
        skip_dirs = {"tests", "bin", "docs", "design", "static", "data", "requirements", ".venv", ".git",
                     ".github", ".claude"}
        packages = {d.name for d in ROOT.iterdir()
                    if d.is_dir() and d.name not in skip_dirs and (d / "__init__.py").exists()}
        local = {p.stem for p in ROOT.glob("*.py")} | packages
        # Follow the import graph from the top-level modules: a local package counts once something the
        # server loads imports it (lesto/storage/ counts because server.py imports it, TKT-68).
        todo = [p for p in ROOT.glob("*.py") if p.name != "mcp_server.py"]
        seen, found = set(), set()
        while todo:
            f = todo.pop()
            if f in seen:
                continue
            seen.add(f)
            names = third_party_imports(f, module_level_only=True)
            found |= names - local
            for pkg in names & packages:
                todo += sorted((ROOT / pkg).rglob("*.py"))
        declared = set(renv.required_imports(REQ / "server-imports.txt"))
        self.assertEqual(found - declared, set(), "add these to requirements/server-imports.txt")


if __name__ == "__main__":
    unittest.main()
