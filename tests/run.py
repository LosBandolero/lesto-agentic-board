"""bin/test's runner: `unittest discover` on tests/, plus the Postgres gate (TKT-123, ADR-0010 A.4).

    python tests/run.py [unittest discover options, e.g. -k mirror]

On a Postgres run (LESTO_TEST_DATABASE_URL=postgresql://...) it prints one summary line:

    postgres tests ran: N, skipped: M (pending TKT-121: P)

N counts the @postgres_only tests that ran, M those skipped, P every test skipped because the server isn't
on Postgres yet (harness.PENDING_POSTGRES). With LESTO_TEST_REQUIRE_POSTGRES=1 (CI's Postgres job) the run
fails unless it really is a Postgres run, N > 0, M == 0, P == 0, and the SQLite-only skips are exactly the
tests of the committed tests/sqlite_only.txt that the run selected (test_harness checks that list against the
tags on every run). So a misconfigured URL or a server that ignores it can't pass by skipping.

Two options for CI (TKT-149), taken out before the rest goes to unittest:

    --junit-xml PATH   also write the results as JUnit XML (for foreman.yml's junit reports); stdlib only
    --require TEXT     fail unless a test whose id contains TEXT ran and none such was skipped (repeatable),
                       e.g. --require test_ui_logic (a JS shell was found), --require WheelInstall (hatchling was),
                       --require test_shellcheck (shellcheck was)

Leaks fail the run (TKT-287). bin/test turns ResourceWarning into an error, but a warning raised while an object
is being finalized can't fail anything: Python prints "Exception ignored ... ResourceWarning: unclosed socket"
and carries on. LeakWatch catches those, and Result collects garbage around every test, so an unclosed socket or
file is an error of the test that left it, on every run alike, not a line that shows up when the collector
happens to run. To see where a leaked object was created, print the warnings instead of raising them:
`.venv/bin/python -X tracemalloc=10 -W always::ResourceWarning tests/run.py -k that_test`.
"""
import gc
import os
import sys
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import harness  # noqa: E402

EXPECTED_SQLITE_ONLY = HERE / "sqlite_only.txt"


def expected_sqlite_only():
    lines = EXPECTED_SQLITE_ONLY.read_text().splitlines()
    return {ln.strip() for ln in lines if ln.strip() and not ln.lstrip().startswith("#")}


class LeakWatch:
    """Collects the ResourceWarnings Python could only report as "Exception ignored": those raised (the filter
    is `error`) while an object was finalized. Anything else unraisable goes to the hook that was there before."""

    def __init__(self):
        self.found = []
        self._previous = []

    def __enter__(self):
        self._previous.append(sys.unraisablehook)
        sys.unraisablehook = self._hook
        return self

    def __exit__(self, *exc):
        sys.unraisablehook = self._previous.pop()

    def _hook(self, unraisable):
        if not isinstance(unraisable.exc_value, ResourceWarning):
            return self._previous[0](unraisable)
        self.found.append(f"ResourceWarning: {unraisable.exc_value}")  # text only: never keep the object alive

    def take(self):
        """What was found since the last call, after a full collection: an object in a reference cycle (a
        socket held by its server's handler, say) is finalized only by the collector."""
        gc.collect()
        found, self.found = self.found, []
        return found


LEAKS = LeakWatch()


class Result(unittest.TextTestResult):
    """Remembers every test it started, so the gate can tell which tagged tests ran, and reports what a test
    left unclosed as an error of that test (inside `with LEAKS`)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = []
        self.durations = {}
        self._t0 = {}

    def startTest(self, test):
        self.add_leaks(test, "before this test started (a class or module fixture, or an import)")
        super().startTest(test)
        self.started.append(test)
        self._t0[id(test)] = time.monotonic()

    def add_leaks(self, test, when):
        for text in LEAKS.take():
            self.errors.append((test, f"RESOURCE LEAK found {when}:\n{text}\n"))

    def stopTest(self, test):
        self.add_leaks(test, "after this test")
        super().stopTest(test)
        if id(test) in self._t0:
            self.durations[id(test)] = time.monotonic() - self._t0.pop(id(test))


class Runner(unittest.TextTestRunner):
    resultclass = Result


def postgres_gate(result, require):
    """(summary line or None, list of problems)."""
    if harness.DIALECT != "postgresql":
        return None, ([f"{harness.REQUIRE_POSTGRES_VAR}=1 but {harness.TEST_URL_VAR} is not a postgresql:// URL"]
                      if require else [])
    skipped = {id(t): reason for t, reason in result.skipped}
    # from result.skipped itself: a skip raised in setUpClass never reaches startTest
    pending = sum(reason == harness.PENDING_POSTGRES for _, reason in result.skipped)
    ran = pg_skipped = 0
    sqlite_skips = set()
    for test in result.started:
        tag, reason = harness.dialect_of(test), skipped.get(id(test))
        if tag == "postgresql":
            if reason is None:
                ran += 1
            else:
                pg_skipped += 1
        elif tag == "sqlite" and reason is not None:
            sqlite_skips.add(test.id())
    summary = f"postgres tests ran: {ran}, skipped: {pg_skipped} (pending TKT-121: {pending})"
    if not require:
        return summary, []
    problems = []
    if ran == 0:
        problems.append("no Postgres test ran")
    if pg_skipped:
        problems.append(f"{pg_skipped} Postgres-only test(s) skipped")
    if pending:
        problems.append(f"{pending} test(s) skipped as '{harness.PENDING_POSTGRES}'")
    # of the listed tests, those this run selected (all of them unless bin/test -k ... filtered)
    expected = expected_sqlite_only() & {t.id() for t in result.started}
    if sqlite_skips != expected:
        extra, missing = sorted(sqlite_skips - expected), sorted(expected - sqlite_skips)
        problems.append(f"SQLite-only skips differ from {EXPECTED_SQLITE_ONLY.name}: "
                        f"unexpected {extra[:5]}, not skipped {missing[:5]}")
    return summary, problems


def require_gate(result, wanted):
    """Problems for each text in `wanted` that no test id containing it ran for, or that such a test skipped.
    A skip raised in setUpClass never starts a test and is in result.skipped only, as
    'setUpClass (module.Class)', so the skips are matched on their description too."""
    problems = []
    skipped = {id(t) for t, _ in result.skipped}
    for text in wanted:
        skips = [f"{t.id()}: {why}" for t, why in result.skipped if text in t.id() or text in str(t)]
        ran = sum(text in t.id() and id(t) not in skipped for t in result.started)
        if skips:
            problems.append(f"{len(skips)} test(s) matching {text!r} skipped, e.g. {skips[0]}")
        elif not ran:
            problems.append(f"no test matching {text!r} ran")
    return problems


def junit_xml(result, seconds):
    """The run as JUnit XML: one <testcase> per started test, plus failed subtests and class or module level
    errors and skips, which belong to no started test."""
    started = {id(t) for t in result.started}
    outcome, extra = {}, []
    entries = ([("failure", t, x) for t, x in result.failures] + [("error", t, x) for t, x in result.errors]
               + [("failure", t, "unexpected success") for t in result.unexpectedSuccesses]
               + [("skipped", t, x) for t, x in result.skipped])
    for kind, t, text in entries:
        if id(t) not in started:
            extra.append((t, kind, text))
        elif id(t) not in outcome:
            outcome[id(t)] = (kind, text)
    suite = ET.Element("testsuite", name="lesto", time=f"{seconds:.3f}")
    counts = {"failure": 0, "error": 0, "skipped": 0}
    cases = [(t, *outcome.get(id(t), (None, None)), result.durations.get(id(t), 0.0)) for t in result.started]
    for t, kind, text, secs in cases + [(t, kind, text, 0.0) for t, kind, text in extra]:
        tid = t.id()
        cls, name = tid.rsplit(".", 1) if "." in tid and " " not in tid else ("lesto", tid)
        el = ET.SubElement(suite, "testcase", classname=cls, name=name, time=f"{secs:.3f}")
        if kind:
            counts[kind] += 1
            lines = str(text).strip().splitlines()
            child = ET.SubElement(el, kind, message=(lines[-1] if lines else kind)[:300])
            if kind != "skipped":
                child.text = str(text)
    suite.set("tests", str(len(suite)))
    for kind, n in counts.items():
        suite.set({"failure": "failures", "error": "errors"}.get(kind, kind), str(n))
    return ET.ElementTree(suite)


def split_options(argv):
    """(junit path or None, [--require texts], the remaining args for unittest)."""
    junit, require, rest = None, [], []
    it = iter(argv)
    for a in it:
        if a in ("--junit-xml", "--require"):
            v = next(it, None)
            if v is None:
                raise SystemExit(f"bin/test: {a} needs a value")
            if a == "--junit-xml":
                junit = v
            else:
                require.append(v)
        else:
            rest.append(a)
    return junit, require, rest


def main(argv):
    junit, require, argv = split_options(argv)
    t0 = time.monotonic()
    with LEAKS:
        prog = unittest.main(module=None, argv=["bin/test", "discover", "-s", str(HERE), "-t", str(HERE), *argv],
                             testRunner=Runner, exit=False)
        late = LEAKS.take()  # left by the last class's or module's teardown: no test to pin them on
    for text in late:
        print(f"RESOURCE LEAK found after the last test:\n{text}", file=sys.stderr)
    summary, problems = postgres_gate(prog.result, os.environ.get(harness.REQUIRE_POSTGRES_VAR) == "1")
    if summary:
        print(summary, file=sys.stderr)
    for p in problems:
        print(f"POSTGRES GATE FAILED: {p}", file=sys.stderr)
    required = require_gate(prog.result, require)
    for p in required:
        print(f"REQUIRED TESTS FAILED: {p}", file=sys.stderr)
    if junit:
        os.makedirs(os.path.dirname(os.path.abspath(junit)), exist_ok=True)
        junit_xml(prog.result, time.monotonic() - t0).write(junit, encoding="utf-8", xml_declaration=True)
    return 0 if prog.result.wasSuccessful() and not problems and not required and not late else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
