"""bin/test's runner: `unittest discover` on tests/, plus the Postgres gate (TKT-123, ADR-0010 A.4).

    python tests/run.py [unittest discover options, e.g. -k mirror]

On a Postgres run (LESTO_TEST_DATABASE_URL=postgresql://...) it prints one summary line:

    postgres tests ran: N, skipped: M (pending TKT-121: P)

N counts the @postgres_only tests that ran, M those skipped, P every test skipped because the server isn't
on Postgres yet (harness.PENDING_POSTGRES). With LESTO_TEST_REQUIRE_POSTGRES=1 (CI's Postgres job) the run
fails unless it really is a Postgres run, N > 0, M == 0, P == 0, and the SQLite-only skips are exactly the
tests of the committed tests/sqlite_only.txt that the run selected (test_harness checks that list against the
tags on every run). So a misconfigured URL or a server that ignores it can't pass by skipping.

Three options for CI (TKT-149, TKT-347), taken out before the rest goes to unittest:

    --junit-xml PATH   also write the results as JUnit XML (for foreman.yml's junit reports); stdlib only
    --require TEXT     fail unless a test whose id contains TEXT ran and none such was skipped (repeatable),
                       e.g. --require test_ui_logic (a JS shell was found), --require WheelInstall (hatchling was),
                       --require test_shellcheck (shellcheck was)
    --part K/N         run part K of N only (the public CI runs the suite as N parallel jobs)

Parts (TKT-347). Every test file belongs to exactly one of the N parts, and K = 1..N together run what a run
without --part runs. The files are tests/test*.py (test_files); split_parts hands them out heaviest first, each
to the part that is lightest so far, by the seconds in tests/timings.txt (one column for SQLite, one for
PostgreSQL: the part uses the one it runs on). A file that is not in the table, such as a new one, weighs the
table's median, so it runs too, and its part follows from the file names and the table alone. A part lets
unittest load the whole suite, as a whole run does, and then runs the tests of its own files only (Part.select),
so every part knows the whole list of tests. It prints its files first. A test that discovery loaded from a
file outside the list fails every part, so nothing can fall between the parts. The gates hold over the N parts
together:

    --require TEXT     checked, exactly as above, by every part that owns a file with a test matching TEXT;
                       the other parts say which part that is and pass. If no test in the whole suite
                       matches, every part fails.
    Postgres gate      every part checks all of it, except that "no Postgres test ran" fails only the parts that
                       hold Postgres-only tests.

Each file has one owner, so neither can be skipped in all parts without one of them failing.

Leaks fail the run (TKT-287). bin/test turns ResourceWarning into an error, but a warning raised while an object
is being finalized can't fail anything: Python prints "Exception ignored ... ResourceWarning: unclosed socket"
and carries on. LeakWatch catches those, and Result collects garbage around every test, so an unclosed socket or
file is an error of the test that left it, on every run alike, not a line that shows up when the collector
happens to run. To see where a leaked object was created, print the warnings instead of raising them:
`.venv/bin/python -X tracemalloc=10 -W always::ResourceWarning tests/run.py -k that_test`.
"""
import gc
import os
import signal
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
TIMINGS = HERE / "timings.txt"
PATTERN = "test*.py"  # unittest discover's own default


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


class SignalWatch:
    """What SIGINT and SIGTERM do in this process, checked after every test (TKT-349). A test that calls the
    server's main() or serve_external() in-process, or sets a handler to try something, must put them back:
    left ignored, the rest of the run could not be stopped with Ctrl-C, every server it starts would inherit an
    ignored SIGINT, and a later test about signals would test something else."""
    SIGNALS = (signal.SIGINT, signal.SIGTERM)

    def __init__(self):
        self.expected = {sig: signal.getsignal(sig) for sig in self.SIGNALS}

    def take(self):
        """What a test left changed, as text; and the handlers are put back, so one test is blamed, not all.
        Python's wakeup fd too (signal.set_wakeup_fd, which the server sets): left behind, every later signal
        would write a byte to whatever has that descriptor number by then."""
        found = []
        fd = signal.set_wakeup_fd(-1)   # the only way to read it; nothing in the tests keeps one
        if fd != -1:
            found.append(f"signal.set_wakeup_fd was left at descriptor {fd}")
        for sig, was in self.expected.items():
            now = signal.getsignal(sig)
            if now is not was:
                found.append(f"{sig.name} was left as {now!r}; before it was {was!r}")
                signal.signal(sig, was)
        return found


SIGNALS = SignalWatch()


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
        for text in SIGNALS.take():
            self.errors.append((test, f"SIGNAL HANDLER CHANGED, found {when}:\n{text}\n"))

    def stopTest(self, test):
        self.add_leaks(test, "after this test")
        super().stopTest(test)
        if id(test) in self._t0:
            self.durations[id(test)] = time.monotonic() - self._t0.pop(id(test))


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


class Runner(unittest.TextTestRunner):
    resultclass = Result
    select = None  # a part's choice out of the loaded tests: a function of their list (main sets it)

    def run(self, test):
        """Runs the tests, or with `select` those it picks, in the order they were loaded. It counts the
        Postgres-only ones first (a suite drops each test it has run), for the gate of a part:
        result.postgres_only."""
        tests = list(flatten(test))
        if self.select is not None:
            tests = self.select(tests)
            test = unittest.TestSuite(tests)
        tagged = sum(harness.dialect_of(t) == "postgresql" for t in tests)
        result = super().run(test)
        result.postgres_only = tagged
        return result


def postgres_gate(result, require, holds_postgres=True):
    """(summary line or None, list of problems). holds_postgres=False is a part (--part) whose files have no
    Postgres-only test: it has none to run, and the part that holds them answers for "no Postgres test ran"."""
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
    if ran == 0 and holds_postgres:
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


def test_files(top=HERE):
    """The test files of `top`, sorted: what `unittest discover` loads (its pattern, top level only; tests/ has
    no packages). Part.select fails the part if discovery ever loads a test from another file."""
    return sorted(f.name for f in Path(top).glob(PATTERN) if f.is_file())


def file_of(test):
    """The test file a loaded test comes from. For a file that could not be imported, or that skipped itself
    on import, unittest loads a stand-in test named after the module."""
    cls = type(test)
    if cls.__module__ == "unittest.loader":
        return test._testMethodName + ".py"
    return cls.__module__ + ".py"


def read_timings(path=TIMINGS):
    """{file name: (tenths of a second on SQLite, on PostgreSQL)} from the table. Whole numbers, so that sums
    and comparisons come out the same on every machine."""
    table = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        name, lite, pg = line.split()
        if name in table:
            raise ValueError(f"{Path(path).name}: {name} is there twice")
        table[name] = (round(float(lite) * 10), round(float(pg) * 10))
    return table


def weights_for(files, dialect, table=None):
    """{file: weight} for `files` on that dialect; a file the table does not have weighs the column's median."""
    table = read_timings() if table is None else table
    column = 1 if dialect == "postgresql" else 0
    known = sorted(row[column] for row in table.values())
    default = known[(len(known) - 1) // 2] if known else 1
    return {f: table[f][column] if f in table else default for f in files}


def split_parts(weights, n):
    """The files of {file: weight} as n lists, each file in exactly one: heaviest first (the name decides between
    equals), each to the part that is lightest so far (the lowest number between equals)."""
    parts, loads = [[] for _ in range(n)], [0] * n
    for name in sorted(weights, key=lambda f: (-weights[f], f)):
        k = min(range(n), key=lambda i: (loads[i], i))
        parts[k].append(name)
        loads[k] += weights[name]
    return [sorted(p) for p in parts]


def parse_part(text):
    """(K, N) of "K/N", 1 <= K <= N."""
    k, sep, n = text.partition("/")
    if not (sep and k.isascii() and n.isascii() and k.isdigit() and n.isdigit() and 1 <= int(k) <= int(n)):
        raise SystemExit(f"bin/test: --part wants K/N with 1 <= K <= N, e.g. --part 2/4; got {text!r}")
    return int(k), int(n)


class Part:
    """Part k of n of the suite: which files it runs, and what it answers for."""

    def __init__(self, k, n, files, weights):
        self.k, self.n, self.files, self.weights = k, n, list(files), weights
        self.parts = split_parts(weights, n)
        self.mine = self.parts[k - 1]
        self.owner = {f: i + 1 for i, part in enumerate(self.parts) for f in part}
        self.require, self.notes, self.problems = [], [], []

    def select(self, tests, wanted):
        """The tests of this part's files, out of all that discovery loaded. Also settles, from the ids of all
        of them, which of the --require texts this part checks (self.require): those that match a test of one of
        its files. A text that matches no test at all is a problem in every part, and so is a test from a file
        that is in no part."""
        homeless = sorted({file_of(t) for t in tests} - set(self.owner))
        if homeless:
            self.problems.append(f"tests were loaded from {homeless[:5]}, which no part runs (not a "
                                 f"{PATTERN} file of tests/)")
        for text in wanted:
            owners = sorted({self.owner[file_of(t)] for t in tests if text in t.id() and file_of(t) in self.owner})
            if not owners:
                self.problems.append(f"no test matching {text!r} was loaded, so no part can run one")
            elif self.k in owners:
                self.require.append(text)
            else:
                self.notes.append(f"--require {text!r}: no test of this part matches; checked by part "
                                  f"{', '.join(map(str, owners))} of {self.n}")
        mine = set(self.mine)
        kept = [t for t in tests if file_of(t) in mine]
        total, own = sum(self.weights.values()), sum(self.weights[f] for f in self.mine)
        self.notes.insert(0, f"{len(self.mine)} of {len(self.files)} test files, {len(kept)} of {len(tests)} tests, "
                             f"weight {own / 10:.0f} of {total / 10:.0f} s in {TIMINGS.name}: {' '.join(self.mine)}")
        return kept


def split_options(argv):
    """(junit path or None, [--require texts], (K, N) or None, the remaining args for unittest)."""
    junit, require, part, rest = None, [], None, []
    it = iter(argv)
    for a in it:
        if a in ("--junit-xml", "--require", "--part"):
            v = next(it, None)
            if v is None:
                raise SystemExit(f"bin/test: {a} needs a value")
            if a == "--junit-xml":
                junit = v
            elif a == "--part":
                if part:
                    raise SystemExit("bin/test: --part is there twice")
                part = parse_part(v)
            else:
                require.append(v)
        else:
            rest.append(a)
    return junit, require, part, rest


def main(argv):
    junit, require, split, argv = split_options(argv)
    part, runner = None, Runner
    if split:
        files = test_files()
        part = Part(*split, files, weights_for(files, harness.DIALECT))
        if not part.mine:   # more parts than test files: a green run of no tests would say nothing (TKT-349)
            raise SystemExit(f"bin/test: part {part.k}/{part.n} holds no test file (there are {len(files)}); "
                             f"use fewer parts")
        wanted = require

        def select(tests):
            kept = part.select(tests, wanted)
            for note in part.notes:
                print(f"part {part.k}/{part.n}: {note}", file=sys.stderr)
            return kept

        class runner(Runner):
            pass
        runner.select = staticmethod(select)
    t0 = time.monotonic()
    with LEAKS:
        prog = unittest.main(module=None, argv=["bin/test", "discover", "-s", str(HERE), "-t", str(HERE), *argv],
                             testRunner=runner, exit=False)
        late = LEAKS.take()  # left by the last class's or module's teardown: no test to pin them on
    for text in late:
        print(f"RESOURCE LEAK found after the last test:\n{text}", file=sys.stderr)
    changed = SIGNALS.take()
    for text in changed:
        print(f"SIGNAL HANDLER CHANGED, found after the last test:\n{text}", file=sys.stderr)
    late = late + changed
    summary, problems = postgres_gate(prog.result, os.environ.get(harness.REQUIRE_POSTGRES_VAR) == "1",
                                      holds_postgres=not part or prog.result.postgres_only > 0)
    if summary:
        print(summary, file=sys.stderr)
    for p in problems:
        print(f"POSTGRES GATE FAILED: {p}", file=sys.stderr)
    required = require_gate(prog.result, part.require if part else require)
    for p in required:
        print(f"REQUIRED TESTS FAILED: {p}", file=sys.stderr)
    for p in part.problems if part else []:
        print(f"PART FAILED: {p}", file=sys.stderr)
    if junit:
        os.makedirs(os.path.dirname(os.path.abspath(junit)), exist_ok=True)
        junit_xml(prog.result, time.monotonic() - t0).write(junit, encoding="utf-8", xml_declaration=True)
    ok = prog.result.wasSuccessful() and not problems and not required and not late
    return 0 if ok and not (part and part.problems) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
