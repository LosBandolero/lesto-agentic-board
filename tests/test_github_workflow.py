"""The public CI workflow, .github/workflows/ci.yml (TKT-238, ADR-0018).

GitHub's own parser isn't here and the suite has no YAML library, so these read the file's shape as text, like
tests/test_foreman_yml.py. They pin what must not widen by accident:

- the only trigger is a push to main: no pull requests, no other branch, no schedule, no manual or chained run
- the token is read-only and no secret is named
- every action is actions/checkout or actions/setup-python at a full commit sha, every image has a digest
- every job has the repository guard, so the copy of this file in the private repository never starts a runner
- the jobs are the ones ADR-0018 names and they can't pass by skipping

problems() does the checking and takes the text, so Mutations can show that each rule really catches its breach.
A real run on GitHub is not tested here: it can't be, before the public repository exists.
"""
import os
import re
import unittest

from harness import ROOT

WORKFLOWS = ROOT / ".github" / "workflows"
FILE = WORKFLOWS / "ci.yml"
TEXT = FILE.read_text(encoding="utf-8")

PUBLIC_REPO = "LosBandolero/lesto-agentic-board"   # the only repository the jobs may run in
PRIVATE_REPO = "LosBandolero/lesto"                # Foreman is the CI here (ADR-0014): no job may run
GUARD = f"    if: github.repository == '{PUBLIC_REPO}'"
JOBS = ("dco", "typecheck", "test", "postgres", "wheel")
TOP_KEYS = ("name", "on", "permissions", "concurrency", "env", "jobs")
USES = re.compile(r"\s+(?:- )?uses: actions/(?:checkout|setup-python)@[0-9a-f]{40} # v\d+\.\d+\.\d+")
# Words that have no business in this file, in any position: other triggers, secrets, and ways to hide a failure.
FORBIDDEN = ("pull_request", "schedule", "cron", "workflow_dispatch", "workflow_call", "workflow_run",
             "repository_dispatch", "merge_group", "secrets", "GITHUB_TOKEN", "github.token", "id-token",
             "continue-on-error", "self-hosted", "macos", "windows")
# What each job must run, so that a job can't go green by skipping what it is there for.
MUST_RUN = {
    "dco": ("fetch-depth: 0", "- run: ci/dco"),
    "typecheck": ("- run: bin/typecheck",),
    "test": ('python: ["3.10", "3.13"]', "bin/setup --python", "- run: bin/test --require test_ui_logic"),
    "postgres": ('python: ["3.10", "3.13"]', "bin/setup --postgres --python", 'LESTO_TEST_REQUIRE_POSTGRES: "1"',
                 "LESTO_TEST_DATABASE_URL: postgresql://", "@127.0.0.1:5432/lesto_test",
                 "- run: bin/test --require test_ui_logic"),
    "wheel": ("requirements/build.lock", "-m hatchling build -d dist", "bin/test -k test_packaging",
              "--require WheelInstall"),
}


def code_lines(text):
    """The lines that are not blank or a whole-line comment, each without its trailing ` # comment`."""
    out = []
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        out.append(re.sub(r"\s+#.*$", "", line))
    return out


def blocks(lines, indent):
    """{key: its lines, the key line first} for the keys at exactly `indent` spaces, in order. Lines before the
    first key are under ""."""
    key_at = re.compile(rf"^ {{{indent}}}([A-Za-z_][\w-]*):")
    out, current = {}, ""
    for line in lines:
        m = key_at.match(line)
        if m:
            current = m.group(1)
            if current in out:
                out[current].append("<the key is there twice>")
        out.setdefault(current, []).append(line)
    return out


def problems(text):
    """What is wrong with a workflow text: [] when it keeps every rule in this module's docstring."""
    found = []
    if "\t" in text:
        found.append("a tab character")
    lines = code_lines(text)
    code = "\n".join(lines)
    top = blocks(lines, 0)
    if tuple(top) != TOP_KEYS:
        found.append(f"top-level keys are {tuple(top)}, expected {TOP_KEYS}")
    if top.get("on") != ["on:", "  push:", "    branches: [main]"]:
        found.append(f"the trigger is not exactly a push to main: {top.get('on')}")
    if top.get("permissions") != ["permissions:", "  contents: read"]:
        found.append(f"the permissions are not exactly contents: read: {top.get('permissions')}")
    if code.count("permissions:") != 1:
        found.append("a job or step sets its own permissions")
    for word in FORBIDDEN:
        if word in code:
            found.append(f"{word!r} is in the workflow")
    if "\n  cancel-in-progress: true" not in "\n".join(top.get("concurrency", [])):
        found.append("the concurrency group does not cancel a superseded run")

    # uses: and image: are read with their comments, which hold the tag of each pinned action
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if re.search(r"\buses\s*:", line) and not USES.fullmatch(line):
            found.append(f"not actions/checkout or actions/setup-python at a full sha with its tag: {line.strip()}")
        if re.search(r"\bimage\s*:", line) and not re.search(r" image: [a-z]+:[\d.]+@sha256:[0-9a-f]{64}$", line):
            found.append(f"an image without a version and digest: {line.strip()}")
    if code.count("uses: actions/checkout@") != code.count("persist-credentials: false"):
        found.append("a checkout keeps its credentials (persist-credentials: false is missing)")

    jobs = blocks(top.get("jobs", [])[1:], 2)
    if tuple(jobs) != JOBS:
        found.append(f"the jobs are {tuple(jobs)}, expected {JOBS}")
    for name, body in jobs.items():
        job_keys = [ln for ln in body if re.match(r"^ {4}\S", ln)]
        if [ln for ln in job_keys if ln.startswith("    if:")] != [GUARD]:
            found.append(f"job {name}: its `if:` is not exactly the repository guard")
        if "    runs-on: ubuntu-24.04" not in job_keys:
            found.append(f"job {name}: does not run on ubuntu-24.04")
        if not any(re.fullmatch(r" {4}timeout-minutes: \d+", ln) for ln in job_keys):
            found.append(f"job {name}: no timeout")
        if not any(ln.startswith("    steps:") for ln in job_keys):
            found.append(f"job {name}: no steps")
        for needle in MUST_RUN.get(name, ()):
            if needle not in "\n".join(body):
                found.append(f"job {name}: {needle!r} is gone")
    return found


class Workflow(unittest.TestCase):
    def test_the_workflow_keeps_every_rule(self):
        self.assertEqual(problems(TEXT), [])

    def test_it_is_the_only_workflow(self):
        """A second file would be a second set of triggers that nothing here reads."""
        self.assertEqual(sorted(p.name for p in WORKFLOWS.iterdir()), ["ci.yml"])
        self.assertEqual(sorted(p.name for p in (ROOT / ".github").iterdir()), ["workflows"])

    def test_the_guard_names_the_public_repository_and_cannot_match_the_private_one(self):
        self.assertNotEqual(PUBLIC_REPO, PRIVATE_REPO)
        self.assertEqual(TEXT.count(GUARD + "\n"), len(JOBS))
        # an exact comparison, not contains() or startsWith(), which the private name would also satisfy
        self.assertNotRegex(TEXT, r"contains\(|startsWith\(|endsWith\(|\|\|")
        self.assertNotRegex(TEXT, rf"'{re.escape(PRIVATE_REPO)}'")

    def test_the_scripts_it_runs_are_executable(self):
        for name in ("ci/dco", "bin/typecheck", "bin/setup", "bin/test"):
            self.assertTrue(os.access(ROOT / name, os.X_OK), name)

    def test_the_wheel_job_follows_ci_wheel(self):
        """ci/wheel finds its Python in macOS locations, so the job repeats its steps: keep the two alike."""
        script = (ROOT / "ci/wheel").read_text()
        for shared in ("-m pip install --require-hashes --no-input", "-r requirements/build.lock",
                       "-m hatchling build -d dist", 'LESTO_TEST_BUILD_PYTHON="$PWD/.build-venv/bin/python"',
                       "bin/test -k test_packaging --require WheelInstall"):
            self.assertIn(shared, script)
            self.assertIn(shared, TEXT)

    def test_the_postgres_image_is_one_the_harness_instructions_name(self):
        self.assertIn("postgres:18.6", (ROOT / "CONTRIBUTING.md").read_text())
        self.assertRegex(TEXT, r"(?m)^        image: postgres:18\.6@sha256:[0-9a-f]{64}$")


class Mutations(unittest.TestCase):
    """Each breach of a rule is found. Without these, a checker that reads nothing would also pass."""

    def breach(self, old, new, expect, count=1):
        self.assertIn(old, TEXT)
        found = problems(TEXT.replace(old, new, count))
        self.assertTrue(any(expect in p for p in found), f"{expect!r} not in {found}")

    def test_a_wider_trigger_is_found(self):
        push = "on:\n  push:\n    branches: [main]\n"
        for wider in ("on:\n  push:\n    branches: [main]\n  pull_request:\n",
                      "on:\n  push:\n    branches: [main]\n  pull_request_target:\n    branches: [main]\n",
                      "on:\n  push:\n    branches: [main]\n  schedule:\n    - cron: '0 3 * * *'\n",
                      "on:\n  push:\n    branches: [main]\n  workflow_dispatch:\n",
                      "on:\n  push:\n    branches: [main, 'release/**']\n",
                      "on:\n  push:\n    branches: ['**']\n",
                      "on:\n  push:\n    branches: [main]\n    tags: ['v*']\n",
                      "on:\n  push:\n",
                      "on: push\n",
                      "on: [push, pull_request]\n",
                      "on:\n  push:\n    branches:\n      - main\n      - dev\n"):
            with self.subTest(wider):
                self.breach(push, wider, "the trigger is not exactly a push to main")

    def test_a_second_on_key_is_found(self):
        self.breach("\npermissions:\n", "\non:\n  pull_request:\n\npermissions:\n", "the trigger is not exactly")

    def test_wider_permissions_are_found(self):
        top = "permissions:\n  contents: read\n"
        for wider in ("permissions:\n  contents: write\n", "permissions: write-all\n",
                      "permissions:\n  contents: read\n  packages: write\n", ""):
            with self.subTest(wider):
                self.breach(top, wider, "permissions")
        self.breach("    runs-on: ubuntu-24.04\n", "    runs-on: ubuntu-24.04\n    permissions:\n      contents: write\n",
                    "a job or step sets its own permissions")

    def test_an_unpinned_or_foreign_action_is_found(self):
        checkout = "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
        for bad in ("uses: actions/checkout@v7", "uses: actions/checkout@v7.0.1", "uses: actions/checkout@main",
                    "uses: actions/checkout@3d3c42e # v7.0.1",
                    "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                    "uses: actions/setup-node@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
                    "uses: someone/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
                    "uses: docker://alpine:3", "uses: ./.github/actions/local"):
            with self.subTest(bad):
                self.breach(checkout, bad, "not actions/checkout or actions/setup-python")

    def test_a_missing_or_changed_guard_is_found_on_every_job(self):
        for n in range(1, len(JOBS) + 1):
            for worse in ("", f"    if: github.repository == '{PRIVATE_REPO}'\n", "    if: always()\n",
                          f"    if: github.repository == '{PUBLIC_REPO}' || true\n",
                          f"    if: github.repository != '{PUBLIC_REPO}'\n",
                          f"    if: startsWith(github.repository, '{PRIVATE_REPO}')\n"):
                with self.subTest(job=JOBS[n - 1], worse=worse):
                    # replace the n-th guard only: the first n become `worse`, then the first n-1 come back
                    text = TEXT.replace(GUARD + "\n", "<<guard>>", n).replace("<<guard>>", GUARD + "\n", n - 1)
                    found = problems(text.replace("<<guard>>", worse))
                    self.assertIn(f"job {JOBS[n - 1]}: its `if:` is not exactly the repository guard", found)
                    self.assertEqual(len([p for p in found if "repository guard" in p]), 1, found)

    def test_a_new_job_without_the_guard_is_found(self):
        extra = "\n  docker:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    steps:\n      - run: echo hi\n"
        found = problems(TEXT + extra)
        self.assertIn("job docker: its `if:` is not exactly the repository guard", found)

    def test_secrets_and_hidden_failures_are_found(self):
        for line, word in (("      - run: echo ${{ secrets.TOKEN }}\n", "secrets"),
                           ("      - run: echo $GITHUB_TOKEN\n", "GITHUB_TOKEN"),
                           ("      - run: ci/dco\n        continue-on-error: true\n", "continue-on-error")):
            with self.subTest(word):
                self.breach("      - run: ci/dco\n", line, repr(word))

    def test_other_breaches_are_found(self):
        self.breach("          persist-credentials: false\n", "", "a checkout keeps its credentials")
        self.breach("  cancel-in-progress: true\n", "  cancel-in-progress: false\n", "does not cancel")
        self.breach("    runs-on: ubuntu-24.04\n", "    runs-on: macos-latest\n", "does not run on ubuntu-24.04")
        self.breach("    timeout-minutes: 5\n", "", "job dco: no timeout")
        self.breach("@sha256:", ":", "an image without a version and digest")
        self.breach(" --require test_ui_logic\n", "\n", "job test: '- run: bin/test --require test_ui_logic' is gone")
        self.breach('      LESTO_TEST_REQUIRE_POSTGRES: "1"\n', "", "job postgres:")
        self.breach(" --require WheelInstall", "", "job wheel:")
        self.breach('        python: ["3.10", "3.13"]', '        python: ["3.13"]', "job test:")

    def test_a_trigger_in_a_comment_is_not_a_breach(self):
        self.assertEqual(problems(TEXT + "# no pull_request, no schedule, no secrets\n"), [])


if __name__ == "__main__":
    unittest.main()
