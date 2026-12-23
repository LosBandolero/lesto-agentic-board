"""The installable package (TKT-62): pyproject.toml, the `lesto` command, and the data dir of an install.

WheelInstall builds the wheel offline (pip wheel --no-build-isolation --no-index), installs it into a temp venv
and runs `lesto --version`, `lesto serve` (temp data dir, random port, /api/health) and `lesto mcp`. It needs
the build backend (hatchling) importable by the test's python, or by the python named in
LESTO_TEST_BUILD_PYTHON; otherwise it is skipped with that reason. The rest needs no build and always runs.
Nothing here uses the network, data/ or port 7777.
"""
import contextlib
import email
import json
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest import mock

import doc_links
from harness import PYTHON, ROOT, assert_safe, clean_env, free_port, load_server_module
from test_runtime_env import load_runtime_env, third_party_imports

VERSION = (ROOT / "VERSION").read_text().strip()

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None


# The web app's dev-only type-check tooling (ADR-0011, TKT-128): never in the wheel or the sdist.
FRONTEND_TOOLING = ("package.json", "package-lock.json", "tsconfig.json", "types", "node_modules")


def tooling_in(names):
    """The archive members (any leading `lesto-X.Y/` sdist directory removed) that are frontend tooling."""
    bad = []
    for n in names:
        parts = n.split("/")
        if re.fullmatch(r"lesto-[^/]+", parts[0]) and not parts[0].endswith(".dist-info"):
            parts = parts[1:]
        if set(parts) & set(FRONTEND_TOOLING):
            bad.append(n)
    return bad


def pyproject():
    if tomllib is None:
        raise unittest.SkipTest("tomllib needs Python 3.11+")
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


def in_range(version, spec):
    """True if `version` satisfies a spec made of >=, <, == clauses (all this project uses)."""
    for clause in spec.split(","):
        op, bound = re.match(r"\s*(>=|<=|==|<|>)\s*(\S+)", clause).groups()
        a, b = vtuple(version), vtuple(bound)
        if not {">=": a >= b, "<=": a <= b, "==": a == b, "<": a < b, ">": a > b}[op]:
            return False
    return True


def wait_healthy(proc, url, log, timeout=20):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise AssertionError(f"server exited with {proc.returncode}:\n{log.read_text()}")
        with contextlib.suppress(OSError):
            with urllib.request.urlopen(url + "/api/health", timeout=2) as r:
                return json.loads(r.read())
        time.sleep(0.1)
    raise AssertionError(f"server did not become healthy:\n{log.read_text()}")


@contextlib.contextmanager
def running(cmd, env, workdir):
    """Run a server command until the block ends; yields (url, health)."""
    port = int(env["LESTO_PORT"])
    log = Path(workdir) / "serve.log"
    with open(log, "w") as out:
        proc = subprocess.Popen(cmd, cwd=workdir, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        url = f"http://127.0.0.1:{port}"
        yield url, wait_healthy(proc, url, log)
    finally:
        proc.terminate()
        proc.wait(timeout=15)


def ui_mcp(url):
    """GET /api/v1/meta's ui.mcp: how this install's MCP server is started (TKT-285)."""
    with urllib.request.urlopen(url + "/api/v1/meta", timeout=5) as r:
        return json.load(r)["ui"]["mcp"]


def mcp_initialize(cmd, env):
    msg = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
    out = subprocess.run(cmd, input=json.dumps(msg) + "\n", env=env, capture_output=True, text=True, timeout=30)
    return json.loads(out.stdout)["result"]


class Pyproject(unittest.TestCase):
    """The metadata, without building anything."""

    def test_version_comes_from_the_version_file(self):
        cfg = pyproject()
        self.assertIn("version", cfg["project"]["dynamic"])
        self.assertEqual(cfg["tool"]["hatch"]["version"]["path"], "VERSION")
        m = re.search(cfg["tool"]["hatch"]["version"]["pattern"], (ROOT / "VERSION").read_text(), re.MULTILINE)
        self.assertEqual(m.group("version"), VERSION)

    def test_license_entry_point_and_python(self):
        p = pyproject()["project"]
        self.assertEqual(p["license"], "Apache-2.0")
        self.assertTrue({"LICENSE", "NOTICE"} <= set(p["license-files"]))
        self.assertEqual(p["scripts"], {"lesto": "lesto.cli:main"})
        self.assertEqual(p["requires-python"], ">=3.10")

    def test_the_wheel_maps_the_checkout_files_into_the_package(self):
        fi = pyproject()["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
        self.assertEqual(fi, {"server.py": "lesto/server.py", "mcp_server.py": "lesto/mcp_server.py",
                              "bin/lesto": "lesto/client.py", "static": "lesto/static", "VERSION": "lesto/VERSION",
                              "docs/api/openapi-v1.json": "lesto/openapi-v1.json"})
        for src in fi:
            self.assertTrue((ROOT / src).exists(), src)
        self.assertEqual(set(fi.values()) & {"lesto/cli.py", "lesto/__init__.py"}, set())  # never shadowed

    def test_no_frontend_tooling_is_packaged(self):
        """ADR-0011: package.json, the lockfile, tsconfig.json, types/ and node_modules/ never ship. A static check
        of the include rules, so it runs without hatchling (WheelInstall checks the built archives)."""
        targets = pyproject()["tool"]["hatch"]["build"]["targets"]
        wheel, sdist = targets["wheel"], targets["sdist"]
        # the wheel: only the lesto package plus the mapped files; no other include rule could pull more in
        self.assertEqual(wheel["packages"], ["lesto"])
        self.assertLessEqual(set(wheel), {"packages", "force-include"}, "a new wheel include rule needs this test")
        self.assertLessEqual(set(sdist), {"only-include"}, "a new sdist include rule needs this test")
        sources = list(wheel["packages"]) + list(wheel["force-include"]) + list(sdist["only-include"])
        for src in sources:
            with self.subTest(src):
                self.assertFalse(set(Path(src).parts) & set(FRONTEND_TOOLING), src)
        # and none of it sits inside a directory that is included whole
        for d in sorted({s for s in sources if (ROOT / s).is_dir()}):
            for name in FRONTEND_TOOLING:
                with self.subTest(dir=d, name=name):
                    self.assertEqual(list((ROOT / d).rglob(name)), [])
        self.assertEqual(tooling_in(["lesto-1.0/package.json", "lesto/static/x.js", "lesto-1.0/types/api.d.ts",
                                     "lesto-1.0.dist-info/METADATA", "x/node_modules/a"]),
                         ["lesto-1.0/package.json", "lesto-1.0/types/api.d.ts", "x/node_modules/a"])

    def test_lock_pins_are_inside_the_declared_ranges(self):
        """One contract (ADR-0010 §7, TKT-136): every dependency the wheel declares is pinned for the checkout's
        .venv, inside the declared range, so the venv and a pip install never run different major versions."""
        renv = load_runtime_env()
        p = pyproject()["project"]
        for in_file, reqs in (("runtime.in", p["dependencies"]), ("postgres.in", p["optional-dependencies"]["postgres"])):
            pins = {renv.norm(x["name"]): x["version"] for x in renv.parse_in((ROOT / "requirements" / in_file).read_text())[0]}
            for req in reqs:
                name, spec = re.match(r"([A-Za-z0-9._-]+)(?:\[[^\]]*\])?\s*(.*)", req).groups()
                with self.subTest(req):
                    self.assertIn(renv.norm(name), pins, f"{name} is declared but not pinned in requirements/{in_file}")
                    self.assertTrue(in_range(pins[renv.norm(name)], spec),
                                    f"requirements/{in_file} pins {name}=={pins[renv.norm(name)]}, outside {spec}")

    def test_project_urls_are_the_public_repository(self):
        """TKT-241: what PyPI and `pip show` print is the public repository, not the private one."""
        self.assertEqual(pyproject()["project"]["urls"], {
            "Homepage": "https://github.com/LosBandolero/lesto-agentic-board",
            "Issues": "https://github.com/LosBandolero/lesto-agentic-board/issues"})

    def test_build_lock_pins_the_declared_build_backend(self):
        """CI's wheel stage builds with requirements/build.lock (TKT-149): the pinned hatchling must satisfy
        [build-system].requires, and the lock must hold nothing else from the runtime set."""
        renv = load_runtime_env()
        (req,) = pyproject()["build-system"]["requires"]
        name, spec = re.match(r"([A-Za-z0-9._-]+)\s*(.*)", req).groups()
        pins = {renv.norm(x["name"]): x["version"] for x in renv.parse_in((ROOT / "requirements" / "build.in").read_text())[0]}
        self.assertIn(renv.norm(name), pins)
        self.assertTrue(in_range(pins[renv.norm(name)], spec), f"build.in pins {name}=={pins[renv.norm(name)]}, not {spec}")
        self.assertFalse({"sqlalchemy", "alembic", "psycopg"} & set(pins))

    def test_in_range(self):
        self.assertTrue(in_range("2.0.57", ">=2.0,<3"))
        self.assertFalse(in_range("3.0.0", ">=2.0,<3"))
        self.assertFalse(in_range("1.12.9", ">=1.13,<2"))

    def test_package_modules_are_stdlib_only(self):
        """`lesto mcp` and the CLI must run without the server's dependencies (ADR-0010 §7)."""
        for f in sorted((ROOT / "lesto").glob("*.py")):
            with self.subTest(f.name):
                self.assertEqual(third_party_imports(f, module_level_only=False) - {"lesto"}, set())


class DataDir(unittest.TestCase):
    """Where the default DB lives: ./data in a checkout, LESTO_DATA_DIR when set, else the platform data dir."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-pkg-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.mod = load_server_module(self.tmp)

    def env(self, **extra):
        return mock.patch.dict(os.environ, clean_env(**extra), clear=True)

    def test_checkout_keeps_data(self):
        self.assertTrue(self.mod.IN_CHECKOUT)
        with self.env():
            self.assertEqual(self.mod.default_data_dir(), ROOT / "data")

    def test_lesto_data_dir_wins(self):
        for name in ("LESTO_DATA_DIR", "BATON_DATA_DIR"):
            with self.subTest(name), self.env(**{name: str(self.tmp / "d")}):
                self.assertEqual(self.mod.default_data_dir(), (self.tmp / "d").resolve())

    def test_mcp_setup_per_install_kind(self):
        """TKT-285: what the setup guide shows. A package has the `lesto` command; a checkout has only its files,
        and its path is left out for a caller who may not read the board."""
        root = self.tmp / "my clone"
        checkout = {"install": "checkout", "command": ["python3", str(root / "mcp_server.py")]}
        self.assertEqual(self.mod.mcp_setup(True, root=root, in_checkout=True), checkout)
        self.assertEqual(self.mod.mcp_setup(False, root=root, in_checkout=True), {"install": "checkout"})
        for with_path in (True, False):
            self.assertEqual(self.mod.mcp_setup(with_path, root=root, in_checkout=False),
                             {"install": "package", "command": ["lesto", "mcp"]})
        self.assertEqual(self.mod.mcp_setup(True)["command"], ["python3", str(ROOT / "mcp_server.py")])
        with mock.patch.object(self.mod, "IN_CHECKOUT", False):
            self.assertEqual(self.mod.mcp_setup(True)["install"], "package")

    def test_an_install_uses_the_platform_data_dir(self):
        with self.env(HOME=str(self.tmp)), mock.patch.object(self.mod, "IN_CHECKOUT", False):
            got, expected = self.mod.default_data_dir(), self.mod.platform_data_dir()
        self.assertEqual(got, expected)
        self.assertIn(self.tmp, got.parents)
        self.assertNotIn("site-packages", got.parts)

    def test_platform_data_dirs(self):
        home = self.tmp
        with self.env(HOME=str(home)):
            with mock.patch.object(self.mod.sys, "platform", "darwin"):
                self.assertEqual(self.mod.platform_data_dir(), home / "Library" / "Application Support" / "lesto")
            if os.name != "nt":
                with mock.patch.object(self.mod.sys, "platform", "linux"):
                    self.assertEqual(self.mod.platform_data_dir(), home / ".local" / "share" / "lesto")
                    with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(home / "xdg")}):
                        self.assertEqual(self.mod.platform_data_dir(), home / "xdg" / "lesto")
                    with mock.patch.dict(os.environ, {"XDG_DATA_HOME": "relative/ignored"}):  # XDG: must be absolute
                        self.assertEqual(self.mod.platform_data_dir(), home / ".local" / "share" / "lesto")

    def test_server_py_puts_its_db_in_lesto_data_dir(self):
        data = self.tmp / "data-dir"
        env = clean_env(LESTO_HOST="127.0.0.1", LESTO_PORT=free_port(), LESTO_DATA_DIR=data)
        with running([PYTHON, "-u", str(ROOT / "server.py")], env, self.tmp) as (url, health):
            self.assertTrue(health["ok"])
        self.assertTrue((data / "lesto.db").is_file())


class CheckoutCommand(unittest.TestCase):
    """python3 -m lesto from a checkout runs the checkout's files (no install needed)."""

    def test_version(self):
        r = subprocess.run([PYTHON, "-m", "lesto", "--version"], cwd=ROOT, env=clean_env(), capture_output=True,
                           text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f"lesto {VERSION}"), r.stderr)

    def test_serve_and_mcp(self):
        tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-pkg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        port = free_port()
        cmd = [PYTHON, "-m", "lesto", "serve", "--port", str(port), "--data-dir", str(tmp / "d")]
        env = clean_env(LESTO_PORT=port, PYTHONPATH=ROOT)
        with running(cmd, env, tmp) as (url, health):
            self.assertEqual(health["version"], VERSION)
            info = mcp_initialize([PYTHON, "-m", "lesto", "mcp"], clean_env(LESTO_URL=url, PYTHONPATH=ROOT))
            self.assertEqual(info["serverInfo"], {"name": "lesto", "version": VERSION})
            # TKT-285: a checkout has no `lesto` command, so the board's setup guide gets the file to run
            mcp = ui_mcp(url)
            self.assertEqual(mcp, {"install": "checkout", "command": ["python3", str(ROOT / "mcp_server.py")]})
            info = mcp_initialize([PYTHON, *mcp["command"][1:]], clean_env(LESTO_URL=url))
            self.assertEqual(info["serverInfo"], {"name": "lesto", "version": VERSION})
        self.assertTrue((tmp / "d" / "lesto.db").is_file())


def build_python():
    """A python that can import the build backend: this one, or LESTO_TEST_BUILD_PYTHON."""
    for py in (sys.executable, os.environ.get("LESTO_TEST_BUILD_PYTHON")):
        if py and subprocess.run([py, "-c", "import hatchling, pip"], capture_output=True).returncode == 0:
            return py
    return None


class WheelInstall(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.build_py = build_python()
        if not cls.build_py:
            raise unittest.SkipTest("the build backend (hatchling) is not installed for this python; "
                                    "set LESTO_TEST_BUILD_PYTHON to a python that has it")
        cls.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-wheel-"))
        try:
            cls._build_and_install()
        except BaseException:
            shutil.rmtree(cls.tmp, ignore_errors=True)
            raise

    @classmethod
    def _build_and_install(cls):
        run = lambda *cmd: subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=True,
                                          env=clean_env(PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1"))
        dist = cls.tmp / "dist"
        try:
            run(cls.build_py, "-m", "pip", "wheel", "--no-build-isolation", "--no-deps", "--no-index",
                "-w", str(dist), str(ROOT))
        except subprocess.CalledProcessError as e:
            raise AssertionError(f"wheel build failed:\n{e.stdout}\n{e.stderr}")
        (cls.wheel,) = dist.glob("lesto-*.whl")
        venv = cls.tmp / "venv"
        run(sys.executable, "-m", "venv", "--without-pip", str(venv))
        cls.vpy = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        cls.lesto = venv / ("Scripts/lesto.exe" if os.name == "nt" else "bin/lesto")
        run(cls.build_py, "-m", "pip", "--python", str(cls.vpy), "install", "--no-deps", "--no-index", str(cls.wheel))
        # The declared dependencies come from this test's own environment (offline), not from PyPI.
        site = run(str(cls.vpy), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])").stdout.strip()
        cls.site = Path(site)
        paths = dict.fromkeys(sysconfig.get_paths()[k] for k in ("purelib", "platlib"))
        (cls.site / "_lesto_test_deps.pth").write_text("".join(p + "\n" for p in paths))

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def workdir(self):
        d = assert_safe(tempfile.mkdtemp(prefix="lesto-wheel-run-", dir=self.tmp))
        return d

    def test_wheel_contents_and_metadata(self):
        with zipfile.ZipFile(self.wheel) as z:
            names = set(z.namelist())
            info = next(n for n in names if n.endswith(".dist-info/METADATA"))
            meta = z.read(info).decode()
            entry = z.read(info.replace("METADATA", "entry_points.txt")).decode()
        for f in ("lesto/__init__.py", "lesto/cli.py", "lesto/server.py", "lesto/mcp_server.py", "lesto/client.py",
                  "lesto/VERSION", "lesto/static/index.html", "lesto/static/favicon.svg", "lesto/openapi-v1.json",
                  # the data layer and its migrations ship inside the package (TKT-68)
                  "lesto/storage/runner.py", "lesto/storage/migrations/env.py",
                  "lesto/storage/migrations/versions/0001_baseline.py"):
            self.assertIn(f, names)
        self.assertFalse([n for n in names if n.startswith(("data/", "lesto/data/", "tests/", "bin/"))])
        self.assertFalse([n for n in names if "__pycache__" in n or n.endswith((".db", ".pyc"))])
        self.assertEqual(tooling_in(names), [], "frontend tooling in the wheel (ADR-0011)")
        self.assertRegex(meta, rf"(?m)^Version: {re.escape(VERSION)}$")
        self.assertRegex(meta, r"(?m)^License-Expression: Apache-2\.0$")
        self.assertRegex(meta, r"(?m)^Requires-Python: >=3\.10$")
        self.assertRegex(meta, r"(?mi)^Requires-Dist: sqlalchemy<3,>=2\.0$")
        self.assertRegex(meta, r"(?mi)^Requires-Dist: alembic<2,>=1\.13$")
        self.assertRegex(meta, r"(?m)^Provides-Extra: postgres$")
        self.assertRegex(meta, r"(?m)^Requires-Dist: psycopg\[binary\]<4,>=3\.1; extra == ['\"]postgres['\"]$")
        self.assertIn("lesto = lesto.cli:main", entry)
        self.assertTrue(any(n.endswith(".dist-info/licenses/LICENSE") for n in names))
        self.assertTrue(any(n.endswith(".dist-info/licenses/NOTICE") for n in names))

    def test_the_long_description_has_no_relative_link_or_image(self):
        """TKT-283: the description is the PyPI project page, where `docs/mcp.md` or `docs/images/board.png` leads
        nowhere. What the wheel and the sdist carry is the README, in Markdown, with absolute targets only."""
        out = self.tmp / "sdist-description"
        r = subprocess.run([self.build_py, "-m", "hatchling", "build", "-t", "sdist", "-d", str(out)], cwd=ROOT,
                           capture_output=True, text=True, timeout=300, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (sdist,) = out.glob("lesto-*.tar.gz")
        with tarfile.open(sdist) as tf:
            (pkg_info,) = [n for n in tf.getnames() if n.count("/") == 1 and n.endswith("/PKG-INFO")]
            metadata = {"sdist PKG-INFO": tf.extractfile(pkg_info).read().decode("utf-8")}
        with zipfile.ZipFile(self.wheel) as z:
            (info,) = [n for n in z.namelist() if n.endswith(".dist-info/METADATA")]
            metadata["wheel METADATA"] = z.read(info).decode("utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name, raw in metadata.items():
            with self.subTest(name):
                message = email.message_from_string(raw)
                # what `twine check` wants: a content type an index can render, and a description
                self.assertEqual(message["Description-Content-Type"], "text/markdown")
                self.assertIsNone(message["Description"], "the description is the body, not a folded header")
                description = message.get_payload()
                self.assertEqual(description.strip(), readme.strip())
                self.assertEqual(doc_links.relative_targets(description), [])
                self.assertIn(doc_links.RAW + "docs/images/board.png", doc_links.targets(description))

    def test_sdist_has_no_frontend_tooling(self):
        """ADR-0011, TKT-128: built from this checkout, which may hold node_modules/ from bin/typecheck."""
        out = self.tmp / "sdist"
        r = subprocess.run([self.build_py, "-m", "hatchling", "build", "-t", "sdist", "-d", str(out)], cwd=ROOT,
                           capture_output=True, text=True, timeout=300, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        (sdist,) = out.glob("lesto-*.tar.gz")
        with tarfile.open(sdist) as tf:
            names = tf.getnames()
        self.assertTrue(any(n.endswith("/static/index.html") for n in names), names[:20])
        self.assertEqual(tooling_in(names), [], "frontend tooling in the sdist (ADR-0011)")

    def test_version(self):
        r = subprocess.run([str(self.lesto), "--version"], env=clean_env(), capture_output=True, text=True, timeout=30)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, f"lesto {VERSION}"), r.stderr)

    def test_serve_cli_and_mcp(self):
        work = self.workdir()
        port = free_port()
        env = clean_env(LESTO_PORT=port)
        with running([str(self.lesto), "serve", "--port", str(port), "--data-dir", str(work / "d")], env, work) \
                as (url, health):
            self.assertTrue(health["ok"])
            self.assertEqual(health["version"], VERSION)
            with urllib.request.urlopen(url + "/", timeout=5) as r:  # the web app ships as package data
                self.assertIn(b"<html", r.read().lower())
            cli = lambda *a: subprocess.run([str(self.lesto), *a], env=clean_env(LESTO_URL=url, LESTO_ACTOR="pkg"),
                                            capture_output=True, text=True, timeout=30)
            self.assertEqual(cli("project-add", "PK", "Packaged").returncode, 0)
            self.assertIn("PK", cli("projects").stdout)
            self.assertEqual(ui_mcp(url), {"install": "package", "command": ["lesto", "mcp"]})  # TKT-285
            info = mcp_initialize([str(self.lesto), "mcp"], clean_env(LESTO_URL=url))
            self.assertEqual(info["serverInfo"], {"name": "lesto", "version": VERSION})
        self.assertTrue((work / "d" / "lesto.db").is_file())
        self.assertFalse((self.site / "lesto" / "data").exists(), "an install must never write into site-packages")

    def test_db_command(self):
        """`lesto db` in an installed package: the schema of the database `lesto serve` would use (TKT-68)."""
        work = self.workdir()
        env = clean_env(LESTO_DATA_DIR=work / "d")
        db = lambda *a: subprocess.run([str(self.lesto), "db", *a], env=env, capture_output=True, text=True, timeout=60)
        r = db("upgrade")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = db("current")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("schema:   current", r.stdout)
        self.assertIn("0001_baseline", db("history").stdout)
        self.assertTrue((work / "d" / "lesto.db").is_file())

    def test_serve_defaults_to_the_platform_data_dir(self):
        work = self.workdir()
        port = free_port()
        home = work / "home"
        env = clean_env(LESTO_PORT=port, HOME=home)
        env.pop("XDG_DATA_HOME", None)
        with running([str(self.lesto), "serve"], env, work) as (url, health):
            self.assertTrue(health["ok"])
        expected = home / ("Library/Application Support/lesto" if sys.platform == "darwin" else ".local/share/lesto")
        self.assertTrue((expected / "lesto.db").is_file(), sorted(str(p) for p in home.rglob("*")))
        self.assertFalse((self.site / "lesto" / "data").exists())


if __name__ == "__main__":
    unittest.main()
