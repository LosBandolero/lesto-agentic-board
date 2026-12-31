"""The public repository's two GitHub Actions workflows: ci.yml (TKT-238, ADR-0018) and publish.yml (TKT-282).

GitHub's own parser isn't here and the suite has no YAML library, so these read the files' shape as text, like
tests/test_foreman_yml.py. They pin what must not widen by accident.

ci.yml:
- the only trigger is a push to main: no pull requests, no other branch, no schedule, no manual or chained run
- the token is read-only and no secret is named
- every action is actions/checkout or actions/setup-python at a full commit sha, every image has a digest
- every job has the repository guard, so the copy of this file in the private repository never starts a runner
- the jobs are the ones ADR-0018 names and they can't pass by skipping
- test and postgres run the suite in parts (TKT-347): the matrix is exactly the two Pythons times the parts 1..N
  of the one `bin/test --part ${{ matrix.part }}/N` step, with no exclusion and no condition on a step, so no
  part of the suite is left out; every part has the --require texts and the PostgreSQL settings of its job
- the last job, result, needs every other job and fails unless each ended as success: pinned line by line

publish.yml, which uploads the package to PyPI and so is pinned harder:
- the only triggers are a published GitHub release and a manual run; a release starts the PyPI job only, a manual
  run the TestPyPI job only
- the token is read-only; `id-token: write` (trusted publishing) is on the two publish jobs and nowhere else; no
  secret, password or API token is named
- every action is one of five, at a full commit sha, and each job may use only its own
- every job has the repository guard
- the build job builds the way ci/wheel does, then runs ci/publish-check and ci/publish-smoke, and only then
  hands over the files; the two publish jobs are pinned line by line: they download and upload, nothing else

problems() does the checking and takes the text and the rules, so the Mutations classes can show that each rule
really catches its breach. A real run on GitHub is not tested here.
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

from harness import ROOT, assert_safe

WORKFLOWS = ROOT / ".github" / "workflows"
FILE = WORKFLOWS / "ci.yml"
TEXT = FILE.read_text(encoding="utf-8")

PUBLIC_REPO = "LosBandolero/lesto-agentic-board"   # the only repository the jobs may run in
PRIVATE_REPO = "LosBandolero/lesto"                # Foreman is the CI here (ADR-0014): no job may run
GUARD = f"    if: github.repository == '{PUBLIC_REPO}'"
JOBS = ("dco", "typecheck", "test", "postgres", "wheel", "result")
CHECKED = JOBS[:-1]                                # the jobs that do the work; result reads how they ended
# result runs whatever became of the others (always()), but still only in the public repository
RESULT_GUARD = f"    if: always() && github.repository == '{PUBLIC_REPO}'"
RESULT_JOB = ["  result:",
              RESULT_GUARD,
              f"    needs: [{', '.join(CHECKED)}]",
              "    runs-on: ubuntu-24.04",
              "    timeout-minutes: 5",
              "    steps:",
              "      - env:",
              *("          %s: ${{ needs.%s.result }}" % (job.upper(), job) for job in CHECKED),
              "        run: |",
              "          bad=0",
              "          for r in %s; do" % " ".join('"%s=$%s"' % (job, job.upper()) for job in CHECKED),
              '            echo "$r"',
              '            case "$r" in *=success) ;; *) bad=1 ;; esac',
              "          done",
              '          exit "$bad"']
PART_JOBS = ("test", "postgres")                   # the jobs that run the suite as parts (TKT-347)
PART_RUN = re.compile(r" {6}- run: bin/test --part \$\{\{ matrix\.part \}\}/([1-9]\d*) --require \S")
TOP_KEYS = ("name", "on", "permissions", "concurrency", "env", "jobs")
CI_ACTIONS = ("actions/checkout", "actions/setup-python")
# Words that have no business in this file, in any position: other triggers, secrets, and ways to hide a failure.
FORBIDDEN = ("pull_request", "schedule", "cron", "workflow_dispatch", "workflow_call", "workflow_run",
             "repository_dispatch", "merge_group", "secrets", "GITHUB_TOKEN", "github.token", "id-token",
             "continue-on-error", "self-hosted", "macos", "windows")
# What each job must run, so that a job can't go green by skipping what it is there for.
MUST_RUN = {
    "dco": ("fetch-depth: 0", "- run: ci/dco"),
    "typecheck": ("- run: bin/typecheck",),
    "test": ('python: ["3.10", "3.13"]', "bin/setup --python", "&& shellcheck --version",
             "- run: bin/test --part ${{ matrix.part }}/4 --require test_ui_logic --require test_shellcheck"),
    "postgres": ('python: ["3.10", "3.13"]', "bin/setup --postgres --python", 'LESTO_TEST_REQUIRE_POSTGRES: "1"',
                 "LESTO_TEST_DATABASE_URL: postgresql://", "@127.0.0.1:5432/lesto_test",
                 "- run: bin/test --part ${{ matrix.part }}/4 --require test_ui_logic"),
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


def sub_block(body, key):
    """The lines of a job's `key:` (the key line first, then what is nested in it); [] when the job has none."""
    out, inside = [], False
    for line in body[1:]:
        if re.match(rf"^ {{4}}{re.escape(key)}:", line):
            inside = True
        elif inside and re.match(r"^ {0,4}\S", line):
            inside = False
        if inside:
            out.append(line)
    return out


class Rules:
    """What one workflow file must keep. The defaults are ci.yml's."""
    on = ["on:", "  push:", "    branches: [main]"]
    on_name = "a push to main"
    cancel = "true"                 # concurrency: a newer run of the same ref replaces the older one
    jobs = JOBS
    forbidden = FORBIDDEN
    must_run = MUST_RUN
    actions = {None: CI_ACTIONS}    # job -> the actions it may use; None is every job not named
    guards = {"result": RESULT_GUARD}   # job -> its exact `if:` line, when it is more than the repository guard
    permissions = {}                # job -> its exact `permissions:` lines; a job not named may have none
    counts = {}                     # text -> how often it is in the file, comments apart
    order = {}                      # job -> texts that must be in its body in this order
    exact = {"result": RESULT_JOB}  # job -> its exact lines, comments apart
    parts = PART_JOBS               # the jobs that run the suite as the parts 1..N of a matrix
    # job -> its exact timeout in minutes (TKT-349). A part takes 6 to 9 minutes; the limit is about three times
    # that, so a hung part ends long before GitHub's own 6 hours. Changing one is a decision: change it here too.
    timeouts = {"test": 20, "postgres": 25}


CI = Rules()


def problems(text, rules=CI):
    """What is wrong with a workflow text: [] when it keeps every rule in this module's docstring."""
    found = []
    if "\t" in text:
        found.append("a tab character")
    lines = code_lines(text)
    code = "\n".join(lines)
    top = blocks(lines, 0)
    if tuple(top) != TOP_KEYS:
        found.append(f"top-level keys are {tuple(top)}, expected {TOP_KEYS}")
    if top.get("on") != rules.on:
        found.append(f"the trigger is not exactly {rules.on_name}: {top.get('on')}")
    if top.get("permissions") != ["permissions:", "  contents: read"]:
        found.append(f"the permissions are not exactly contents: read: {top.get('permissions')}")
    if code.count("permissions:") != 1 + len(rules.permissions):
        found.append("a job or step sets its own permissions")
    for word in rules.forbidden:
        if word in code:
            found.append(f"{word!r} is in the workflow")
    for word, times in rules.counts.items():
        if code.count(word) != times:
            found.append(f"{word!r} is in the workflow {code.count(word)} times, expected {times}")
    if f"\n  cancel-in-progress: {rules.cancel}" not in "\n".join(top.get("concurrency", [])):
        found.append(f"the concurrency group does not have cancel-in-progress: {rules.cancel}")

    # uses: and image: are read with their comments, which hold the tag of each pinned action
    allowed = sorted({a for names in rules.actions.values() for a in names})
    uses = re.compile(rf"\s+(?:- )?uses: (?:{'|'.join(map(re.escape, allowed))})@[0-9a-f]{{40}} # v\d+\.\d+\.\d+")
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            continue
        if re.search(r"\buses\s*:", line) and not uses.fullmatch(line):
            found.append(f"not an allowed action ({', '.join(allowed)}) at a full sha with its tag: {line.strip()}")
        if re.search(r"\bimage\s*:", line) and not re.search(r" image: [a-z]+:[\d.]+@sha256:[0-9a-f]{64}$", line):
            found.append(f"an image without a version and digest: {line.strip()}")
    if code.count("uses: actions/checkout@") != code.count("persist-credentials: false"):
        found.append("a checkout keeps its credentials (persist-credentials: false is missing)")
    pins = {}
    for action, sha in re.findall(r"uses: (\S+)@([0-9a-f]{40})", code):
        pins.setdefault(action, set()).add(sha)
    for action, shas in pins.items():
        if len(shas) > 1:
            found.append(f"{action} is pinned to {len(shas)} different commits")

    jobs = blocks(top.get("jobs", [])[1:], 2)
    if tuple(jobs) != rules.jobs:
        found.append(f"the jobs are {tuple(jobs)}, expected {rules.jobs}")
    for name, body in jobs.items():
        job_keys = [ln for ln in body if re.match(r"^ {4}\S", ln)]
        if [ln for ln in job_keys if ln.startswith("    if:")] != [rules.guards.get(name, GUARD)]:
            found.append(f"job {name}: its `if:` is not exactly the repository guard")
        if sub_block(body, "permissions") != rules.permissions.get(name, []):
            found.append(f"job {name}: its permissions are not exactly {rules.permissions.get(name, 'none')}")
        if "    runs-on: ubuntu-24.04" not in job_keys:
            found.append(f"job {name}: does not run on ubuntu-24.04")
        if not any(re.fullmatch(r" {4}timeout-minutes: \d+", ln) for ln in job_keys):
            found.append(f"job {name}: no timeout")
        if name in rules.timeouts and f"    timeout-minutes: {rules.timeouts[name]}" not in job_keys:
            found.append(f"job {name}: its timeout is not {rules.timeouts[name]} minutes")
        if not any(ln.startswith("    steps:") for ln in job_keys):
            found.append(f"job {name}: no steps")
        joined = "\n".join(body)
        for needle in rules.must_run.get(name, ()):
            if needle not in joined:
                found.append(f"job {name}: {needle!r} is gone")
        may_use = rules.actions.get(name, rules.actions.get(None, ()))
        for action in re.findall(r"uses: ([^@\s]+)", joined):
            if action not in may_use:
                found.append(f"job {name}: may not use {action}")
        at = [joined.find(needle) for needle in rules.order.get(name, ())]
        if -1 in at or at != sorted(at):
            found.append(f"job {name}: its steps are not in the order {rules.order[name]}")
        if name in rules.exact and body != rules.exact[name]:
            found.append(f"job {name}: is not line for line the pinned job")
    for name in rules.parts:
        found += part_problems(name, jobs.get(name, []))
    return found


def part_problems(name, body):
    """What is wrong with a job that runs the suite as parts: it must run `bin/test --part ${{ matrix.part }}/N`
    once, on a matrix of exactly the two Pythons times the parts 1..N, and nothing may take a part out again."""
    tests = [ln for ln in body if "bin/test" in ln]
    as_part = PART_RUN.match(tests[0]) if len(tests) == 1 else None
    if not as_part:
        return [f"job {name}: does not run bin/test exactly once, as `--part ${{{{ matrix.part }}}}/N --require ...`"]
    found = []
    n = int(as_part.group(1))
    strategy = ["    strategy:", "      fail-fast: false", "      matrix:", '        python: ["3.10", "3.13"]',
                f"        part: [{', '.join(str(k) for k in range(1, n + 1))}]"]
    if sub_block(body, "strategy") != strategy:
        found.append(f"job {name}: its matrix is not exactly Python 3.10 and 3.13 times the parts 1..{n}, "
                     "with fail-fast: false")
    if "\n".join(body).count("matrix.part") != 1:
        found.append(f"job {name}: matrix.part is used outside the bin/test step")
    if any(re.match(r"^ {5,}(- )?if:", ln) for ln in body):
        found.append(f"job {name}: a step has a condition, so a part could skip its tests")
    return found


# ---------------------------------------------------------------------------------------------- publish.yml
PUBLISH_FILE = WORKFLOWS / "publish.yml"
PUBLISH_TEXT = PUBLISH_FILE.read_text(encoding="utf-8")
CHECKOUT = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
UPLOAD = "actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9"
DOWNLOAD = "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333"
PYPI_PUBLISH = "pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086"
TESTPYPI_URL = "          repository-url: https://test.pypi.org/legacy/"


def publish_job(name, event, environment, *with_lines):
    """A publish job, line for line: it waits for build, downloads its files and uploads them. No checkout and no
    `run:`: nothing of the repository runs in the job that holds the OIDC token."""
    return [f"  {name}:",
            f"{GUARD} && github.event_name == '{event}'",
            "    needs: build",
            "    runs-on: ubuntu-24.04",
            "    timeout-minutes: 10",
            f"    environment: {environment}",
            "    permissions:",
            "      id-token: write",
            "    steps:",
            f"      - uses: {DOWNLOAD}",
            "        with:",
            "          name: dist",
            "          path: dist/",
            f"      - uses: {PYPI_PUBLISH}",
            *with_lines]


class PublishRules(Rules):
    on = ["on:", "  release:", "    types: [published]", "  workflow_dispatch:"]
    on_name = "a published release or a manual run"
    cancel = "false"                # an upload that has started is never cut off
    jobs = ("build", "publish-pypi", "publish-testpypi")
    # No other trigger, no secret or token (trusted publishing needs none), no way to hide a failure or to make
    # the index accept less, no inputs (nothing a person types reaches a shell), and no cache: a cache is shared
    # between runs, and nothing shared may reach the files that get published.
    forbidden = ("pull_request", "push", "schedule", "cron", "workflow_call", "workflow_run", "repository_dispatch",
                 "merge_group", "secrets", "GITHUB_TOKEN", "github.token", "password", "user:", "continue-on-error",
                 "skip-existing", "skip_existing", "verify-metadata", "attestations", "packages-dir", "inputs",
                 "cache", "self-hosted", "macos", "windows", "write-all", "always()", "!cancelled", "failure()")
    must_run = {"build": ('python-version: "3.13"', "bin/setup --python", "requirements/build.lock",
                          "-m hatchling build -d dist", "bin/test -k test_packaging", "--require WheelInstall",
                          "      - run: ci/publish-check\n", '      - run: ci/publish-smoke "$(command -v python)"\n',
                          "          name: dist\n", "          path: dist/\n", "          if-no-files-found: error")}
    actions = {"build": ("actions/checkout", "actions/setup-python", "actions/upload-artifact"),
               None: ("actions/download-artifact", "pypa/gh-action-pypi-publish")}
    guards = {"publish-pypi": f"{GUARD} && github.event_name == 'release'",
              "publish-testpypi": f"{GUARD} && github.event_name == 'workflow_dispatch'"}
    permissions = {"publish-pypi": ["    permissions:", "      id-token: write"],
                   "publish-testpypi": ["    permissions:", "      id-token: write"]}
    counts = {"id-token": 2, "environment:": 2, "needs:": 2, "repository-url": 1, "workflow_dispatch": 2,
              "github.event_name": 2, "${{": 1, "pypa/gh-action-pypi-publish@": 2}
    # the files are checked and tried before they are handed over, and the hand-over is the last step
    parts = ()
    timeouts = {}
    order = {"build": ("uses: actions/checkout@", "-m hatchling build -d dist", "bin/test -k test_packaging",
                       "- run: ci/publish-check", "- run: ci/publish-smoke", "uses: actions/upload-artifact@")}
    exact = {"publish-pypi": publish_job("publish-pypi", "release", "pypi"),
             "publish-testpypi": publish_job("publish-testpypi", "workflow_dispatch", "testpypi",
                                             "        with:", TESTPYPI_URL)}


PUBLISH = PublishRules()


class Workflow(unittest.TestCase):
    def test_the_workflow_keeps_every_rule(self):
        self.assertEqual(problems(TEXT), [])

    def test_there_are_exactly_two_workflows(self):
        """Another file would be another set of triggers that nothing here reads."""
        self.assertEqual(sorted(p.name for p in WORKFLOWS.iterdir()), ["ci.yml", "publish.yml"])
        # ISSUE_TEMPLATE holds issue forms, which start nothing (tests/test_issue_templates.py, TKT-289)
        self.assertEqual(sorted(p.name for p in (ROOT / ".github").iterdir()), ["ISSUE_TEMPLATE", "workflows"])

    def test_the_guard_names_the_public_repository_and_cannot_match_the_private_one(self):
        self.assertNotEqual(PUBLIC_REPO, PRIVATE_REPO)
        self.assertEqual(TEXT.count(GUARD + "\n"), len(CHECKED))
        self.assertEqual(TEXT.count(RESULT_GUARD + "\n"), 1)
        self.assertEqual("\n".join(code_lines(TEXT)).count("github.repository"), len(JOBS))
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
        self.breach("    runs-on: ubuntu-24.04\n", "    runs-on: ubuntu-24.04\n    permissions:\n      id-token: write\n",
                    "job dco: its permissions are not exactly none")

    def test_an_unpinned_or_foreign_action_is_found(self):
        checkout = "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
        for bad in ("uses: actions/checkout@v7", "uses: actions/checkout@v7.0.1", "uses: actions/checkout@main",
                    "uses: actions/checkout@3d3c42e # v7.0.1",
                    "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
                    "uses: actions/setup-node@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
                    "uses: someone/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
                    "uses: actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2",
                    "uses: pypa/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3",
                    "uses: docker://alpine:3", "uses: ./.github/actions/local"):
            with self.subTest(bad):
                self.breach(checkout, bad, "not an allowed action (actions/checkout, actions/setup-python)")

    def test_a_missing_or_changed_guard_is_found_on_every_job(self):
        for n in range(1, len(CHECKED) + 1):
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
        self.breach("  cancel-in-progress: true\n", "  cancel-in-progress: false\n", "cancel-in-progress: true")
        self.breach("    runs-on: ubuntu-24.04\n", "    runs-on: macos-latest\n", "does not run on ubuntu-24.04")
        self.breach("    timeout-minutes: 5\n", "", "job dco: no timeout")
        self.breach("@sha256:", ":", "an image without a version and digest")
        self.breach(" --require test_ui_logic --require test_shellcheck\n", "\n", "job test: '- run: bin/test --part "
                    "${{ matrix.part }}/4 --require test_ui_logic --require test_shellcheck' is gone")
        self.breach(" --require test_shellcheck\n", "\n", "job test:")   # TKT-278: the lints may not skip
        self.breach(" && shellcheck --version\n", "\n", "job test: '&& shellcheck --version' is gone")
        self.breach('      LESTO_TEST_REQUIRE_POSTGRES: "1"\n', "", "job postgres:")
        self.breach(" --require WheelInstall", "", "job wheel:")
        self.breach('        python: ["3.10", "3.13"]', '        python: ["3.13"]', "job test:")

    def test_a_trigger_in_a_comment_is_not_a_breach(self):
        self.assertEqual(problems(TEXT + "# no pull_request, no schedule, no secrets\n"), [])

    def nth(self, old, new, n):
        """TEXT with the n-th `old` replaced (1 is the test job's, 2 the postgres job's)."""
        self.assertEqual(TEXT.count(old), 2, old)
        return TEXT.replace(old, "<<here>>", n).replace("<<here>>", old, n - 1).replace("<<here>>", new)

    def test_the_timeout_of_a_part_job_is_pinned(self):
        """TKT-349: the limit is what ends a hung part; 360 (GitHub's default) or 2 would pass "has a timeout"."""
        for job, minutes in (("test", 20), ("postgres", 25)):
            line = f"    timeout-minutes: {minutes}\n"
            self.assertEqual(TEXT.count(line), 1, line)
            for worse in ("    timeout-minutes: 360\n", "    timeout-minutes: 2\n", f"    timeout-minutes: {minutes}0\n"):
                with self.subTest(job=job, worse=worse):
                    self.assertIn(f"job {job}: its timeout is not {minutes} minutes",
                                  problems(TEXT.replace(line, worse)))

    def test_a_missing_part_is_found_in_both_jobs(self):
        """TKT-347: a part that no job runs is a share of the suite that is never tested, on a green run."""
        parts, strategy = "        part: [1, 2, 3, 4]\n", "    strategy:\n      fail-fast: false\n"
        for n, job in enumerate(PART_JOBS, 1):
            for worse in ("        part: [1, 2, 3]\n", "        part: [2, 3, 4]\n", "        part: [1, 2, 4, 4]\n",
                          "        part: [1, 2, 3, 4, 5]\n", "        part: [0, 1, 2, 3]\n", "        part: [1]\n", "",
                          parts + "        exclude:\n          - part: 2\n",
                          parts + "        include:\n          - part: 4\n            python: '3.9'\n"):
                with self.subTest(job=job, worse=worse):
                    self.assertIn(f"job {job}: its matrix is not exactly Python 3.10 and 3.13 times the parts 1..4, "
                                  "with fail-fast: false", problems(self.nth(parts, worse, n)))
            with self.subTest(job=job, worse="fail-fast"):
                for worse in ("    strategy:\n", "    strategy:\n      fail-fast: true\n",
                              strategy + "      max-parallel: 1\n"):
                    found = problems(self.nth(strategy, worse, n))
                    self.assertTrue(any(p.startswith(f"job {job}: its matrix is not exactly") for p in found), found)

    def test_a_part_count_that_differs_from_the_parts_is_found(self):
        for n, job in enumerate(PART_JOBS, 1):
            for old, new in (("/4 --require", "/5 --require"), ("/4 --require", "/3 --require"),
                             ("/4 --require", "/8 --require")):
                with self.subTest(job=job, new=new):
                    found = problems(self.nth("--part ${{ matrix.part }}" + old, "--part ${{ matrix.part }}" + new, n))
                    self.assertTrue(any(p.startswith(f"job {job}: its matrix is not exactly") for p in found), found)

    def test_a_job_that_does_not_run_its_part_is_found(self):
        run = "bin/test --part ${{ matrix.part }}/4 --require"
        expect = "does not run bin/test exactly once, as `--part ${{ matrix.part }}/N --require ...`"
        for n, job in enumerate(PART_JOBS, 1):
            for worse in ("bin/test --require", "bin/test --part 1/4 --require", "bin/test --part ${{ matrix.part }}/0 "
                          "--require", "bin/test --part ${{ matrix.python }}/4 --require", "bin/test -k x --part "
                          "${{ matrix.part }}/4 --require", "bin/test --part ${{ matrix.part }}/4",
                          "true # " + run, "bin/test --version\n      - run: " + run):
                with self.subTest(job=job, worse=worse):
                    self.assertIn(f"job {job}: {expect}", problems(self.nth(run, worse, n)))
        for n, job in enumerate(PART_JOBS, 1):
            with self.subTest(job=job, worse="a condition"):
                found = problems(self.nth("      - run: " + run, "      - if: matrix.part == 1\n        run: " + run, n))
                self.assertTrue([p for p in found if p.startswith(f"job {job}:")], found)
                step = "      - run: " + run
                line = TEXT[TEXT.index(step):].split("\n", 1)[0] if n == 1 else TEXT[TEXT.rindex(step):].split("\n", 1)[0]
                found = problems(TEXT.replace(line + "\n", line + "\n        if: matrix.part != 2\n"))
                self.assertIn(f"job {job}: a step has a condition, so a part could skip its tests", found)

    def test_every_part_has_what_its_job_requires(self):
        """A part is the job's one bin/test step with the job's env, so each part has the --require texts and
        each postgres part the database settings; there is no other place a part could get them from."""
        jobs = blocks(blocks(code_lines(TEXT), 0)["jobs"][1:], 2)
        for job, needed in (("test", "--require test_ui_logic --require test_shellcheck"),
                            ("postgres", "--require test_ui_logic")):
            (line,) = [ln for ln in jobs[job] if "bin/test" in ln]
            self.assertEqual(line, "      - run: bin/test --part ${{ matrix.part }}/4 " + needed)
        env = sub_block(jobs["postgres"], "env")
        self.assertEqual(env, ["    env:", "      LESTO_TEST_DATABASE_URL: postgresql://lesto:ci-throwaway@127.0.0.1:"
                               "5432/lesto_test", '      LESTO_TEST_REQUIRE_POSTGRES: "1"'])
        self.assertTrue(sub_block(jobs["postgres"], "services"))        # per job, so one container per part
        self.assertEqual(sub_block(jobs["test"], "services"), [])
        self.assertEqual(TEXT.count("${{ matrix.part }}"), len(PART_JOBS))

    def test_a_weaker_result_job_is_found(self):
        """TKT-347: result is the one thing the owner reads, so each way to make it greener than the run is found."""
        pinned = "job result: is not line for line the pinned job"
        for old, new in (("    needs: [dco, typecheck, test, postgres, wheel]\n", "    needs: [dco, typecheck, test, wheel]\n"),
                         ("    needs: [dco, typecheck, test, postgres, wheel]\n", ""),
                         ("          POSTGRES: ${{ needs.postgres.result }}\n", "          POSTGRES: success\n"),
                         ("          TEST: ${{ needs.test.result }}\n", "          TEST: ${{ needs.dco.result }}\n"),
                         (' "test=$TEST"', ""),
                         ("*=success) ;; *) bad=1 ;;", "*=success) ;; *=skipped) ;; *) bad=1 ;;"),
                         ("*=success) ;; *) bad=1 ;;", "*) ;;"),
                         ('          exit "$bad"\n', "          exit 0\n"),
                         ('          exit "$bad"\n', ""),
                         ("    timeout-minutes: 5\n    steps:\n      - env:", "    timeout-minutes: 5\n    steps:\n"
                          "      - if: failure()\n        env:")):
            with self.subTest(old=old, new=new):
                at = TEXT.index("\n  result:\n")
                self.assertIn(old, TEXT[at:])
                self.assertIn(pinned, problems(TEXT[:at] + TEXT[at:].replace(old, new, 1)))
        guard = "job result: its `if:` is not exactly the repository guard"
        for worse in ("", f"{GUARD}\n", "    if: always()\n", f"    if: always() && github.repository == '{PRIVATE_REPO}'\n",
                      f"    if: success() && github.repository == '{PUBLIC_REPO}'\n",
                      f"    if: ${{{{ !cancelled() }}}} && github.repository == '{PUBLIC_REPO}'\n"):
            with self.subTest(worse=worse):
                self.assertIn(guard, problems(TEXT.replace(RESULT_GUARD + "\n", worse)))
        # without always() the job would be skipped when a part fails, and a skipped job is not a red one
        self.assertIn("always()", RESULT_GUARD)
        # a job added later must be added to what result waits for: the list is built from JOBS
        self.assertEqual(RESULT_JOB[2], "    needs: [dco, typecheck, test, postgres, wheel]")
        self.assertEqual(JOBS[-1], "result")


class Publish(unittest.TestCase):
    """publish.yml as it is."""

    def test_the_workflow_keeps_every_rule(self):
        self.assertEqual(problems(PUBLISH_TEXT, PUBLISH), [])

    def test_ci_and_publish_do_not_pass_each_other_s_rules(self):
        """The two sets of rules are different: neither file is accepted as the other."""
        self.assertTrue(problems(PUBLISH_TEXT, CI))
        self.assertTrue(problems(TEXT, PUBLISH))

    def test_the_guard_names_the_public_repository_and_cannot_match_the_private_one(self):
        self.assertEqual(PUBLISH_TEXT.count(GUARD), len(PUBLISH.jobs))
        self.assertEqual(PUBLISH_TEXT.count(GUARD + "\n"), 1)                  # build
        self.assertEqual(PUBLISH_TEXT.count(GUARD + " && github.event_name == '"), 2)
        # exact comparisons joined by `&&` only: nothing that the private name, or another event, also satisfies
        self.assertNotRegex(PUBLISH_TEXT, r"contains\(|startsWith\(|endsWith\(|\|\||!=|fromJSON|always\(")
        self.assertNotRegex(PUBLISH_TEXT, rf"'{re.escape(PRIVATE_REPO)}'")

    def test_each_trigger_reaches_one_index_only(self):
        """A release uploads to PyPI and a manual run to TestPyPI: the event, the environment and the index of a
        job belong together, and only the TestPyPI job names another index than the action's default (PyPI)."""
        jobs = blocks(blocks(code_lines(PUBLISH_TEXT), 0)["jobs"][1:], 2)
        pypi, test = "\n".join(jobs["publish-pypi"]), "\n".join(jobs["publish-testpypi"])
        self.assertIn("github.event_name == 'release'", pypi)
        self.assertIn("    environment: pypi\n", pypi)
        self.assertNotIn("repository-url", pypi)
        self.assertNotIn("with:\n          repository", pypi)
        self.assertIn("github.event_name == 'workflow_dispatch'", test)
        self.assertIn("    environment: testpypi\n", test)
        self.assertTrue(test.endswith("\n        with:\n" + TESTPYPI_URL))

    def test_only_the_publish_jobs_have_the_oidc_token_and_they_run_no_repository_code(self):
        jobs = blocks(blocks(code_lines(PUBLISH_TEXT), 0)["jobs"][1:], 2)
        for name, body in jobs.items():
            text = "\n".join(body)
            with self.subTest(name):
                if name == "build":
                    self.assertNotIn("id-token", text)
                    self.assertNotIn("environment", text)
                    self.assertNotIn("permissions", text)
                else:
                    self.assertIn("      id-token: write", text)
                    self.assertNotIn("run:", text)
                    self.assertNotIn("actions/checkout", text)
                    self.assertNotIn("contents:", text)

    def test_the_actions_are_pinned_to_the_same_commits_as_in_ci(self):
        for pinned in (CHECKOUT + " # v7.0.1", "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0 # v7.1.0"):
            self.assertIn(pinned, TEXT)
            self.assertIn(pinned, PUBLISH_TEXT)
        for pinned in (UPLOAD + " # v7.0.2", DOWNLOAD + " # v8.0.2", PYPI_PUBLISH + " # v1.14.3"):
            self.assertIn(pinned, PUBLISH_TEXT)

    def test_the_build_job_follows_ci_wheel(self):
        script = (ROOT / "ci/wheel").read_text()
        for shared in ("-m pip install --require-hashes --no-input", "-r requirements/build.lock",
                       "-m hatchling build -d dist", 'LESTO_TEST_BUILD_PYTHON="$PWD/.build-venv/bin/python"',
                       "bin/test -k test_packaging --require WheelInstall"):
            self.assertIn(shared, script)
            self.assertIn(shared, PUBLISH_TEXT)

    def test_the_scripts_it_runs_are_executable(self):
        for name in ("bin/setup", "bin/test", "ci/publish-check", "ci/publish-smoke"):
            self.assertTrue(os.access(ROOT / name, os.X_OK), name)

    def test_the_smoke_script_installs_the_file_in_dist_and_never_the_live_board(self):
        script = (ROOT / "ci/publish-smoke").read_text()
        for needed in ('wheel="$root/dist/lesto-$version-py3-none-any.whl"', "--require-hashes",
                       'requirements/runtime.lock', '--no-deps --no-index --no-input', '"$wheel"',
                       '--data-dir "$tmp/data"', 's.bind(("127.0.0.1", 0))', "(LESTO|BATON|TICKETING)_", "unset",
                       '"lesto $version"', "/api/health", 'rm -rf "$tmp"'):
            self.assertIn(needed, script)
        self.assertNotIn("7777", script)
        self.assertNotRegex(script, r"\btwine\b|pypi\.org|id-token|OIDC")


class PublishMutations(unittest.TestCase):
    """Each breach of a publish.yml rule is found."""

    def breach(self, old, new, expect, count=1):
        self.assertIn(old, PUBLISH_TEXT)
        found = problems(PUBLISH_TEXT.replace(old, new, count), PUBLISH)
        self.assertTrue(any(expect in p for p in found), f"{expect!r} not in {found}")

    def test_a_wider_trigger_is_found(self):
        on = "on:\n  release:\n    types: [published]\n  workflow_dispatch:\n"
        for wider in (on + "  push:\n    tags: ['v*']\n",
                      on + "  pull_request:\n",
                      on + "  pull_request_target:\n",
                      on + "  schedule:\n    - cron: '0 3 * * *'\n",
                      on + "  workflow_run:\n    workflows: [ci]\n",
                      on + "    inputs:\n      index:\n        type: string\n",
                      "on:\n  release:\n  workflow_dispatch:\n",
                      "on:\n  release:\n    types: [published, created]\n  workflow_dispatch:\n",
                      "on:\n  release:\n    types: [prereleased]\n  workflow_dispatch:\n",
                      "on:\n  push:\n    branches: [main]\n",
                      "on: [release, workflow_dispatch]\n",
                      "on: push\n"):
            with self.subTest(wider):
                self.breach(on, wider, "the trigger is not exactly a published release or a manual run")

    def test_wider_permissions_are_found(self):
        top = "permissions:\n  contents: read\n"
        for wider in ("permissions:\n  contents: write\n", "permissions: write-all\n",
                      "permissions:\n  contents: read\n  id-token: write\n", ""):
            with self.subTest(wider):
                self.breach(top, wider, "permissions")
        job = "    permissions:\n      id-token: write\n"
        for n, name in ((1, "publish-pypi"), (2, "publish-testpypi")):
            for wider in ("    permissions:\n      id-token: write\n      contents: write\n",
                          "    permissions:\n      contents: write\n      id-token: write\n",
                          "    permissions: write-all\n",
                          "    permissions:\n      id-token: write\n      attestations: write\n"):
                with self.subTest(job=name, wider=wider):
                    text = PUBLISH_TEXT.replace(job, "<<p>>", n).replace("<<p>>", job, n - 1).replace("<<p>>", wider)
                    self.assertIn(f"job {name}: its permissions are not exactly {PUBLISH.permissions[name]}",
                                  problems(text, PUBLISH))

    def test_the_oidc_token_on_the_build_job_is_found(self):
        """The build job runs the repository's code: it must never be able to ask PyPI for an upload token."""
        found = problems(PUBLISH_TEXT.replace("    timeout-minutes: 15\n", "    timeout-minutes: 15\n" +
                                              "    permissions:\n      id-token: write\n"), PUBLISH)
        self.assertIn("job build: its permissions are not exactly none", found)
        self.assertIn("'id-token' is in the workflow 3 times, expected 2", found)
        found = problems(PUBLISH_TEXT.replace("    timeout-minutes: 15\n", "    timeout-minutes: 15\n" +
                                              "    environment: pypi\n"), PUBLISH)
        self.assertIn("'environment:' is in the workflow 3 times, expected 2", found)

    def test_an_unpinned_or_foreign_action_is_found(self):
        publish = f"uses: {PYPI_PUBLISH} # v1.14.3"
        for bad in ("uses: pypa/gh-action-pypi-publish@release/v1", "uses: pypa/gh-action-pypi-publish@v1.14.3",
                    "uses: pypa/gh-action-pypi-publish@7245906 # v1.14.3", f"uses: {PYPI_PUBLISH}",
                    "uses: someone/gh-action-pypi-publish@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3",
                    "uses: pypa/gh-action-pip-audit@7245906fb61fa33a13554f9d5fb856fe61758086 # v1.14.3",
                    "uses: docker://alpine:3", "uses: ./.github/actions/local"):
            with self.subTest(bad):
                self.breach(publish, bad, "not an allowed action")
        # the two jobs must upload with the same commit of the action
        self.breach(publish, "uses: pypa/gh-action-pypi-publish@" + "0" * 40 + " # v1.14.3",
                    "pypa/gh-action-pypi-publish is pinned to 2 different commits")

    def test_an_action_in_the_wrong_job_is_found(self):
        self.breach(f"      - uses: {UPLOAD} # v7.0.2\n", f"      - uses: {PYPI_PUBLISH} # v1.14.3\n",
                    "job build: may not use pypa/gh-action-pypi-publish")
        self.breach(f"      - uses: {DOWNLOAD} # v8.0.2\n", f"      - uses: {CHECKOUT} # v7.0.1\n",
                    "job publish-pypi: may not use actions/checkout")

    def test_a_missing_or_changed_guard_is_found_on_every_job(self):
        guards = (GUARD + "\n", PUBLISH.guards["publish-pypi"] + "\n", PUBLISH.guards["publish-testpypi"] + "\n")
        for name, guard in zip(PUBLISH.jobs, guards):
            self.assertEqual(PUBLISH_TEXT.count(guard), 1)
            for worse in ("", f"    if: github.repository == '{PRIVATE_REPO}'\n", "    if: always()\n",
                          GUARD + " || true\n", f"    if: github.repository != '{PUBLIC_REPO}'\n",
                          "    if: github.event_name == 'release'\n",
                          f"    if: startsWith(github.repository, '{PRIVATE_REPO}')\n"):
                with self.subTest(job=name, worse=worse):
                    found = problems(PUBLISH_TEXT.replace(guard, worse), PUBLISH)
                    self.assertIn(f"job {name}: its `if:` is not exactly the repository guard", found)
                    self.assertEqual(len([p for p in found if "repository guard" in p]), 1, found)

    def test_a_publish_job_for_the_wrong_event_is_found(self):
        """Swapping or dropping the event would let a manual run upload to PyPI."""
        self.breach("github.event_name == 'release'", "github.event_name == 'workflow_dispatch'",
                    "job publish-pypi: its `if:` is not exactly the repository guard")
        self.breach(" && github.event_name == 'release'", "", "job publish-pypi: its `if:` is not exactly")
        self.breach("github.event_name == 'workflow_dispatch'", "github.event_name == 'release'",
                    "job publish-testpypi: its `if:` is not exactly the repository guard")

    def test_a_changed_publish_job_is_found(self):
        for old, new, job in (
                ("    environment: pypi\n", "    environment: testpypi\n", "publish-pypi"),
                ("    environment: pypi\n", "", "publish-pypi"),
                ("    environment: testpypi\n", "    environment: pypi\n", "publish-testpypi"),
                (TESTPYPI_URL + "\n", "          repository-url: https://upload.pypi.org/legacy/\n", "publish-testpypi"),
                (TESTPYPI_URL + "\n", TESTPYPI_URL + "\n          skip-existing: true\n", "publish-testpypi"),
                ("        with:\n" + TESTPYPI_URL + "\n", "", "publish-testpypi"),
                ("    needs: build\n", "", "publish-pypi"),
                ("    environment: pypi\n", "    environment: pypi\n    continue-on-error: true\n", "publish-pypi"),
                (f"      - uses: {PYPI_PUBLISH} # v1.14.3\n",
                 f"      - run: pip install twine && twine upload dist/*\n      - uses: {PYPI_PUBLISH} # v1.14.3\n",
                 "publish-pypi"),
                (f"      - uses: {PYPI_PUBLISH} # v1.14.3\n",
                 f"      - uses: {PYPI_PUBLISH} # v1.14.3\n        with:\n          password: x\n", "publish-pypi")):
            with self.subTest(old=old, new=new):
                self.breach(old, new, f"job {job}: is not line for line the pinned job")

    def test_a_new_job_is_found(self):
        extra = ("\n  extra:\n    runs-on: ubuntu-24.04\n    timeout-minutes: 5\n    environment: pypi\n"
                 "    permissions:\n      id-token: write\n    steps:\n      - run: echo hi\n")
        found = problems(PUBLISH_TEXT + extra, PUBLISH)
        self.assertIn("job extra: its `if:` is not exactly the repository guard", found)
        self.assertIn("job extra: its permissions are not exactly none", found)
        self.assertTrue(any(p.startswith("the jobs are ") for p in found), found)

    def test_secrets_tokens_and_hidden_failures_are_found(self):
        for line, word in (("      - run: echo ${{ secrets.PYPI_TOKEN }}\n", "secrets"),
                           ("      - run: echo $GITHUB_TOKEN\n", "GITHUB_TOKEN"),
                           ("      - run: ci/publish-check\n        continue-on-error: true\n", "continue-on-error"),
                           ("      - run: ci/publish-check || true\n        if: always()\n", "always()"),
                           ("      - run: ci/publish-check ${{ inputs.version }}\n", "inputs")):
            with self.subTest(word):
                self.breach("      - run: ci/publish-check\n", line, repr(word))
        self.breach('          python-version: "3.13"\n', '          python-version: "3.13"\n          cache: pip\n',
                    "'cache'")
        self.breach("      - run: ci/publish-check\n", "      - run: ci/publish-check ${{ github.ref }}\n",
                    "'${{' is in the workflow 2 times, expected 1")

    def test_a_build_that_skips_a_check_or_hands_over_first_is_found(self):
        self.breach("      - run: ci/publish-check\n", "", "job build: '      - run: ci/publish-check\\n' is gone")
        self.breach('      - run: ci/publish-smoke "$(command -v python)"\n', "", "job build:")
        self.breach(" --require WheelInstall", "", "job build:")
        self.breach("          if-no-files-found: error\n", "", "job build:")
        self.breach("          path: dist/\n", "          path: .\n", "job build:")
        upload = PUBLISH_TEXT[PUBLISH_TEXT.index(f"      - uses: {UPLOAD}"):PUBLISH_TEXT.index("\n  publish-pypi:")]
        check = "      - run: ci/publish-check\n"
        moved = PUBLISH_TEXT.replace(upload, "").replace(check, upload + check)
        self.assertTrue(any("job build: its steps are not in the order" in p for p in problems(moved, PUBLISH)))

    def test_other_breaches_are_found(self):
        self.breach("          persist-credentials: false\n", "", "a checkout keeps its credentials")
        self.breach("  cancel-in-progress: false\n", "  cancel-in-progress: true\n", "cancel-in-progress: false")
        self.breach("    runs-on: ubuntu-24.04\n", "    runs-on: macos-latest\n", "does not run on ubuntu-24.04")
        self.breach("    timeout-minutes: 15\n", "", "job build: no timeout")

    def test_a_trigger_in_a_comment_is_not_a_breach(self):
        self.assertEqual(problems(PUBLISH_TEXT + "# no pull_request, no push, no secrets, no cache\n", PUBLISH), [])


class PublishCheck(unittest.TestCase):
    """ci/publish-check, the build job's gate: run on a copy with its own VERSION and dist/."""

    def setUp(self):
        self.tmp = assert_safe(tempfile.mkdtemp(prefix="lesto-publish-check-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "ci").mkdir()
        shutil.copy2(ROOT / "ci/publish-check", self.tmp / "ci/publish-check")
        self.put("0.4.2", "lesto-0.4.2.tar.gz", "lesto-0.4.2-py3-none-any.whl")

    def put(self, version, *files):
        (self.tmp / "VERSION").write_text(version + "\n")
        shutil.rmtree(self.tmp / "dist", ignore_errors=True)
        (self.tmp / "dist").mkdir()
        for name in files:
            (self.tmp / "dist" / name).write_text("x")

    def run_check(self, event="release", ref="refs/tags/v0.4.2"):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        if event is not None:
            env.update(GITHUB_EVENT_NAME=event, GITHUB_REF=ref)
        r = subprocess.run([str(self.tmp / "ci/publish-check")], env=env, cwd="/", capture_output=True, text=True,
                           timeout=30)
        return r.returncode, r.stdout + r.stderr

    def refused(self, why, **kw):
        code, out = self.run_check(**kw)
        self.assertEqual(code, 1, out)
        self.assertIn(why, out)

    def test_a_release_of_the_matching_tag_passes(self):
        code, out = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertIn("lesto 0.4.2", out)

    def test_a_manual_run_passes_from_a_branch_or_a_tag(self):
        for ref in ("refs/heads/main", "refs/tags/v0.4.2", "refs/heads/some-branch"):
            with self.subTest(ref):
                self.assertEqual(self.run_check("workflow_dispatch", ref)[0], 0)

    def test_a_release_of_another_tag_is_refused(self):
        for ref in ("refs/tags/v0.4.3", "refs/tags/0.4.2", "refs/tags/v0.4.2-rc.1", "refs/tags/v0.4.20",
                    "refs/tags/xv0.4.2", "refs/heads/v0.4.2", "refs/heads/main", "v0.4.2", ""):
            with self.subTest(ref):
                self.refused("expected refs/tags/v0.4.2", ref=ref)

    def test_another_event_or_none_is_refused(self):
        for event in ("push", "pull_request", "schedule", "", None):
            with self.subTest(event):
                self.refused("only a release or a manual run publishes", event=event)

    def test_a_version_that_is_not_plain_is_refused(self):
        for version in ("0.4.2-rc.1", "0.4.2rc1", "0.4", "v0.4.2", "0.4.2.dev1", "01.4.2", "0.4.2 x", ""):
            with self.subTest(version):
                self.put(version, f"lesto-{version}.tar.gz", f"lesto-{version}-py3-none-any.whl")
                self.refused("not MAJOR.MINOR.PATCH", event="workflow_dispatch", ref="refs/heads/main")

    def test_files_of_another_version_missing_or_extra_are_refused(self):
        good = ("lesto-0.4.2.tar.gz", "lesto-0.4.2-py3-none-any.whl")
        for files in (("lesto-0.4.1.tar.gz", "lesto-0.4.1-py3-none-any.whl"), good[:1], good[1:], (),
                      good + ("lesto-0.4.1-py3-none-any.whl",), good + ("other-1.0.tar.gz",), good + (".hidden",),
                      ("lesto-0.4.2.tar.gz", "lesto-0.4.2-cp313-cp313-linux_x86_64.whl")):
            with self.subTest(files):
                self.put("0.4.2", *files)
                self.refused("expected exactly")
        self.put("0.4.2", *good)
        (self.tmp / "dist" / good[1]).write_text("")
        self.refused("is not a file with content")
        shutil.rmtree(self.tmp / "dist")
        self.refused("no dist/ folder")

    def test_it_reads_this_checkout_s_version_form(self):
        """The real VERSION passes the script's own pattern; a pre-release is cut by hand, not by the workflow."""
        self.assertRegex((ROOT / "VERSION").read_text().strip(), r"^\d+\.\d+\.\d+(-[0-9A-Za-z.]+)?$")



if __name__ == "__main__":
    unittest.main()
