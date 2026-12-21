"""The web app's type-check tooling (TKT-128, ADR-0011), checked without Node: package.json pins exactly one
dev-only dependency, the lockfile has it with an integrity hash, tsconfig never emits, every checked JS file opts
in with `// @ts-check`, and bin/typecheck explains itself when Node is missing. bin/test itself stays Node-free.
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from harness import ROOT

EXACT_SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def load_jsonc(path):
    """tsconfig.json allows // comments; ours only uses whole-line ones."""
    lines = [ln for ln in path.read_text().splitlines() if not ln.lstrip().startswith("//")]
    return json.loads("\n".join(lines))


class PackageFiles(unittest.TestCase):
    def setUp(self):
        self.pkg = json.loads((ROOT / "package.json").read_text())
        self.lock = json.loads((ROOT / "package-lock.json").read_text())

    def test_package_json_is_private_module_with_one_pinned_dev_dependency(self):
        self.assertIs(self.pkg.get("private"), True)
        self.assertEqual(self.pkg.get("type"), "module")
        for key in ("dependencies", "optionalDependencies", "peerDependencies", "bundleDependencies"):
            self.assertNotIn(key, self.pkg, "zero runtime dependencies (ADR-0011)")
        dev = self.pkg.get("devDependencies")
        self.assertEqual(list(dev), ["typescript"])
        self.assertRegex(dev["typescript"], EXACT_SEMVER, "pin the exact version, no ranges")

    def test_lockfile_matches_and_has_integrity_hashes(self):
        self.assertGreaterEqual(self.lock.get("lockfileVersion", 0), 3)
        packages = self.lock["packages"]
        self.assertEqual(packages[""]["devDependencies"], self.pkg["devDependencies"])
        self.assertEqual(set(packages), {"", "node_modules/typescript"},
                         "typescript has no dependencies; anything else in the lock is unexpected")
        ts = packages["node_modules/typescript"]
        self.assertEqual(ts["version"], self.pkg["devDependencies"]["typescript"])
        self.assertTrue(ts["resolved"].startswith("https://registry.npmjs.org/typescript/-/typescript-"))
        self.assertRegex(ts["integrity"], r"^sha512-[A-Za-z0-9+/]{86}==$")
        self.assertIs(ts.get("dev"), True)

    def test_node_modules_is_ignored(self):
        self.assertIn("/node_modules/", (ROOT / ".gitignore").read_text().splitlines())


class TsConfig(unittest.TestCase):
    def setUp(self):
        self.cfg = load_jsonc(ROOT / "tsconfig.json")
        self.opts = self.cfg["compilerOptions"]

    def test_checks_js_and_never_emits(self):
        self.assertIs(self.opts["noEmit"], True)
        self.assertIs(self.opts["allowJs"], True)
        self.assertIs(self.opts["checkJs"], True)
        self.assertEqual(self.opts["target"], "ES2022")
        self.assertEqual(self.opts["module"], "ESNext")
        for key in ("outDir", "outFile", "declaration", "emitDeclarationOnly"):
            self.assertNotIn(key, self.opts)

    def test_everything_is_strict(self):
        """TKT-134 (step 6): the whole web app passes under strict, and no file opts out of the check."""
        self.assertIs(self.opts["strict"], True)
        for key in ("noImplicitAny", "strictNullChecks", "useUnknownInCatchVariables"):
            self.assertNotIn(key, self.opts, f"{key} is part of strict; don't switch it off")
        for path in [*sorted((ROOT / "static" / "js").glob("*.js")), ROOT / "static" / "boot.js"]:
            with self.subTest(path.name):
                text = path.read_text()
                for escape in ("@ts-nocheck", "@ts-ignore", "@ts-expect-error"):
                    self.assertNotIn(escape, text)

    def test_checked_js_files_opt_in(self):
        """Only files that opt in with // @ts-check are in the check (step 0); index.html's inline script isn't."""
        files = []
        for entry in self.cfg["include"]:
            path = ROOT / entry
            self.assertTrue(path.exists(), entry)
            files += [path] if path.is_file() else sorted(path.rglob("*.js"))
        self.assertTrue(files, "the check must cover at least one JS file, or it proves nothing")
        for f in files:
            with self.subTest(f.name):
                self.assertEqual(f.read_text().splitlines()[0].strip(), "// @ts-check")
        self.assertTrue((ROOT / "types" / "api.d.ts").is_file())


class TypecheckScript(unittest.TestCase):
    SCRIPT = ROOT / "bin" / "typecheck"

    def test_without_node_it_exits_with_a_hint(self):
        with tempfile.TemporaryDirectory() as tmp:
            # a PATH with dirname but no node or npm
            os.symlink(shutil.which("dirname"), os.path.join(tmp, "dirname"))
            r = subprocess.run(["/bin/sh", str(self.SCRIPT)], capture_output=True, text=True, timeout=30,
                               env={"PATH": tmp, "HOME": tmp})
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("needs Node 22", r.stderr)
        self.assertIn("optional", r.stderr)
        self.assertEqual(r.stdout, "")

    def test_installs_from_the_lockfile_without_scripts(self):
        text = self.SCRIPT.read_text()
        self.assertTrue(os.access(self.SCRIPT, os.X_OK))
        self.assertIn("npm ci --ignore-scripts", text)
        self.assertNotRegex(text, r"npm (install|i) ", "npm install could rewrite the lockfile")
        self.assertIn("npx --no-install tsc -p tsconfig.json", text)

    def test_bin_test_stays_node_free(self):
        for path in (ROOT / "bin" / "test", ROOT / "tests" / "run.py"):
            with self.subTest(path.name):
                self.assertNotRegex(path.read_text(), r"\b(npm|npx|tsc|typecheck)\b")


if __name__ == "__main__":
    unittest.main()
