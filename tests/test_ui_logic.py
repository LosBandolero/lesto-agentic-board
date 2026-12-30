"""Pure UI logic of the web app (the modules in static/js/, entry point main.js), run in macOS's built-in JavaScriptCore
(no Node needed).

Elsewhere (Linux CI) the same modules run in `node` or QuickJS `qjs` if one is on PATH. With no engine at all, the
tests skip and say why (TKT-69).

TKT-130: the page is an ES module. Each test writes a small entry module that imports tests/ui/stubs.js first (stub
DOM and browser globals, so module top levels run harmlessly), then the modules it tests; it puts their exports on
globalThis and runs the test's code, which prints JSON for Python to check. A module's bindings are read-only from
outside, so tests set `state.x` (static/js/state.js) instead of reassigning page globals.

TKT-131: the tests are grouped by module. A test class names the modules it needs in MODULES ("util", "markdown",
"people", "faces", "cards", "api", the features (TKT-133: "feed", "board", ...), "main" for the entry point, or
"boot" for the load watchdog), and its entry imports only those, so a
test of a leaf module never runs the page's own top level.

The shells run a module as `jsc -m entry.mjs`, `node entry.mjs` and `qjs --module entry.mjs`. LESTO_TEST_JS_ENGINE
(jsc, node or qjs) picks the one for the whole suite; EngineTests runs a smoke module in every shell it finds.
"""
import html as html_lib
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import tempfile
import unittest
from html.parser import HTMLParser
from pathlib import Path

from harness import ROOT, ServerTestCase

JSC = Path("/System/Library/Frameworks/JavaScriptCore.framework/Versions/A/Helpers/jsc")
ENGINE_VAR = "LESTO_TEST_JS_ENGINE"
MODULE_FLAGS = {"jsc": ["-m"], "node": [], "qjs": ["--module"]}  # how each shell runs a file as a module


def engine_argv(name):
    """argv prefix that runs a module file in shell `name`, or None when it isn't installed."""
    exe = str(JSC) if name == "jsc" and JSC.exists() else shutil.which(name)
    return [exe, *MODULE_FLAGS[name]] if exe else None


def find_engine(wanted=None):
    """(argv prefix, name) of `wanted`, else of the first shell found: macOS jsc, then jsc/node/qjs on PATH;
    (None, None) when there is none."""
    for name in [wanted] if wanted else list(MODULE_FLAGS):
        argv = engine_argv(name)
        if argv:
            return argv, name
    return None, None


_wanted = os.environ.get(ENGINE_VAR) or None
if _wanted and _wanted not in MODULE_FLAGS:
    raise SystemExit(f"{ENGINE_VAR}={_wanted!r}: expected one of {', '.join(MODULE_FLAGS)}")
ENGINE, ENGINE_NAME = find_engine(_wanted)

STUBS = ROOT / "tests" / "ui" / "stubs.js"
JS_DIR = ROOT / "static" / "js"
MAIN = JS_DIR / "main.js"  # TKT-133: the entry point (was static/app.js)
STATE = JS_DIR / "state.js"
LEAF_MODULES = ("util", "settings", "markdown", "people", "faces", "cards", "api", "snippet",
                "dialog", "session")  # TKT-131..133, TKT-73, TKT-166, TKT-245
# TKT-133: the features, in the order they left app.js. They may import each other (renderBoard is everyone's
# hub, and it calls back into them): only function declarations cross those cycles, which are bound before any
# module body runs.
FEATURE_MODULES = ("feed", "filters", "workflows", "ticket-dialog", "board", "dragdrop", "onboarding",
                   "accounts")  # TKT-72, TKT-246


# TKT-245: the login page is a second, small entry point (static/login.html loads js/login.js). It uses leaves
# only, never a feature module or main.js, so the board's code is not loaded to sign in.
LOGIN = JS_DIR / "login.js"
BOOT = ROOT / "static" / "boot.js"  # TKT-165: the classic load watchdog; it parses as a module too


def module_path(name):
    """static/boot.js for "boot", else static/js/<name>.js (main.js for "main")."""
    return BOOT if name == "boot" else JS_DIR / f"{name}.js"


def entry(modules):
    """The entry module: the stubs, then `modules` with their exports put on globalThis, and `state`.

    Absolute paths as import specifiers: jsc, node and qjs all resolve them (node reads "/..." as a file URL path).
    The stubs come first: imports are evaluated in order, so the modules' top levels find them in place."""
    lines = [f"import {json.dumps(str(STUBS))};"]
    lines += [f"import * as m{i} from {json.dumps(str(module_path(m)))};" for i, m in enumerate(modules)]
    lines.append(f"import {{ state }} from {json.dumps(str(STATE))};")
    lines.append("Object.assign(globalThis, " + ", ".join(f"m{i}" for i in range(len(modules))) + ");" if modules else "")
    return "\n".join(lines) + "\n"


SETUP = r"""
state.META = { ui: { statuses: [['backlog','Backlog','waiting'],['in_progress','In Progress','active'],['in_review','In Review','active'],
                    ['in_test','In Test','active'],['done','Done','ready'],['released','Released','released']]
                   .map(([id, label, kind]) => ({ id, label, kind, color: '#123456' })), photos: [], stuck_days: 3, status_labels: {} },
         types: ['story','task','bug','epic','chore'], priorities: ['lowest','low','medium','high','highest'] };
state.projects = [{ key: 'DEMO' }, { key: 'LL' }];
state.current = 'DEMO';
const T = (title, labels = [], extra = {}) => ({ key: 'DEMO-1', title, labels, type: 'task', priority: 'high',
  assignee: '', blocked: false, blocked_by: [], ...extra });
"""


UNHANDLED = "UNHANDLED REJECTION: "


def run_module(source, engine):
    """Run `source` as the entry module (entry.mjs in a temp dir) in `engine`; the CompletedProcess."""
    with tempfile.TemporaryDirectory() as d:
        entry = Path(d) / "entry.mjs"
        entry.write_text(source)
        return subprocess.run(engine + [str(entry)], capture_output=True, text=True, timeout=30, cwd=d)


def run_js(code, engine, modules):
    """Run a test's `code` after importing `modules` in `engine`: (parsed last line of output, None) or (None, error)."""
    r = run_module(entry(modules) + SETUP + code, engine)
    # "UNHANDLED REJECTION": tests/ui/stubs.js prints it in jsc, where node would exit 1 (TKT-261)
    if r.returncode or not r.stdout.strip() or UNHANDLED in r.stdout:
        return None, f"failed ({r.returncode}): {r.stdout}{r.stderr}"
    return json.loads(r.stdout.strip().splitlines()[-1]), None


@unittest.skipUnless(ENGINE, "no JavaScript shell found: install node (or qjs) to run the UI logic tests; "
                             "macOS has jsc built in")
class UiLogicTestCase(unittest.TestCase):
    MODULES = ()  # what the tests of this class import (TKT-131); see module_path

    def js(self, code, modules=None):
        """Run `code` after importing `modules` (default: the class's MODULES); it must print(JSON.stringify(...))
        once."""
        out, err = run_js(code, ENGINE, self.MODULES if modules is None else modules)
        if err:
            self.fail(f"{ENGINE_NAME} {err}")
        return out


def module_imports(path):
    """The specifiers a module imports, in order."""
    return re.findall(r"^import\s[^;]*?from\s+'([^']+)';", path.read_text(), re.M | re.S)


class ModuleTests(UiLogicTestCase):
    """TKT-130: the page is a module whose mutable state lives in one shared object. TKT-131: its leaf code lives
    in static/js/ modules with explicit exports."""
    MODULES = ("filters", "settings")

    def test_page_runs_as_a_module_and_shares_state(self):
        out = self.js(r"""
          state.current = 'LL'; state.filter.type = 'bug';
          print(JSON.stringify({ strict: (function () { return this === undefined; })(), seenKey: seenKey(),
                                 count: filterCount(), fields: Object.keys(state).sort() }));""")
        self.assertTrue(out["strict"], "module code is strict")
        self.assertEqual(out["seenKey"], "seen.LL", "settings.js reads the state object the test wrote")
        self.assertEqual(out["count"], 1, "and so does filters.js")
        self.assertIn("boardData", out["fields"])
        self.assertEqual(len(out["fields"]), 37)  # TKT-245: me, onLoginPage, leaving, loginTyped

    def test_page_has_no_top_level_variables_left(self):
        """A top-level `let` in a module can't be set by tests or by other modules: it belongs in state.js."""
        for path in [MAIN, LOGIN, *(module_path(m) for m in LEAF_MODULES + FEATURE_MODULES)]:
            with self.subTest(path.name):
                self.assertEqual([ln for ln in path.read_text().splitlines() if re.match(r"(let|var)\s", ln)], [])
        self.assertIn('<script type="module" src="/static/js/main.js"></script>', (ROOT / "static" / "index.html").read_text())

    def test_leaf_modules_depend_only_on_earlier_leaves(self):
        """TKT-131: util <- markdown, people <- faces <- cards, api (TKT-132) on util, and settings (TKT-133) on
        nothing but state. A leaf module never imports
        a feature module, main.js or a later leaf, so leaves have no import cycles."""
        self.assertEqual(sorted(p.stem for p in JS_DIR.glob("*.js")),
                         sorted([*LEAF_MODULES, *FEATURE_MODULES, "state", "main", "login"]))
        for i, name in enumerate(LEAF_MODULES):
            with self.subTest(name):
                allowed = {"./state.js", *(f"./{m}.js" for m in LEAF_MODULES[:i])}
                self.assertLessEqual(set(module_imports(module_path(name))), allowed)
                self.assertRegex(module_path(name).read_text(), r"\nexport \{\n[^}]+\};\n$", "one explicit export list")

    def test_feature_modules_and_the_page_load_every_module(self):
        """TKT-133: features import leaves and other features, never main.js; the page reaches every module through
        main.js's imports, so the browser loads them all."""
        known = {"./state.js", *(f"./{m}.js" for m in LEAF_MODULES + FEATURE_MODULES)}
        for name in FEATURE_MODULES:
            with self.subTest(name):
                self.assertLessEqual(set(module_imports(module_path(name))), known)
                self.assertRegex(module_path(name).read_text(), r"\nexport \{\n[^}]+\};\n$", "one explicit export list")
        seen, todo = set(), [MAIN]
        while todo:
            path = todo.pop()
            if path in seen:
                continue
            seen.add(path)
            todo += [(path.parent / spec).resolve() for spec in module_imports(path)]
        self.assertEqual({p.name for p in seen if p.parent == JS_DIR},
                         {f"{m}.js" for m in ("state", "main", *LEAF_MODULES, *FEATURE_MODULES)})

    def test_the_login_page_loads_leaves_only(self):
        """TKT-245: js/login.js is the login page's entry point. It imports state and leaf modules, never a feature
        or main.js: signing in doesn't load (or run) the board."""
        self.assertLessEqual(set(module_imports(LOGIN)), {"./state.js", *(f"./{m}.js" for m in LEAF_MODULES)})
        self.assertRegex(LOGIN.read_text(), r"\nexport \{\n[^}]+\};\n$", "one explicit export list")
        html = (ROOT / "static" / "login.html").read_text()
        self.assertEqual(re.findall(r'<script[^>]*\bsrc="([^"]+)"', html), ["/static/boot.js", "/static/js/login.js"])

    def test_every_test_is_a_method_of_a_test_class(self):
        """TKT-165: a test_ function outside a class (one once ended up under the __main__ guard) never runs."""
        import ast
        tree = ast.parse(Path(__file__).read_text())
        in_classes = {id(f) for c in tree.body if isinstance(c, ast.ClassDef) for f in c.body}
        stray = [f.name for f in ast.walk(tree)
                 if isinstance(f, ast.FunctionDef) and f.name.startswith("test_") and id(f) not in in_classes]
        self.assertEqual(stray, [])

    def test_each_leaf_module_loads_on_its_own(self):
        """A leaf module runs with only the stubs: none of the page's wiring is needed to test it."""
        for name in LEAF_MODULES:
            with self.subTest(name):
                self.assertTrue(self.js("print(JSON.stringify(typeof filterCount === 'undefined'));", modules=(name,)))


class EngineTests(unittest.TestCase):
    """TKT-130: the module harness works in each shell found here (jsc on macOS, node on Linux CI, qjs if
    installed), not just the one the suite picked. It loads the page and so every module it imports."""

    def test_every_installed_engine_runs_the_page_module(self):
        found = {name: argv for name in MODULE_FLAGS if (argv := engine_argv(name))}
        if not found:
            self.skipTest("no JavaScript shell found")
        code = r"""state.PEOPLE = { 'qa-engineer': { name: 'Priya' } };
          print(JSON.stringify([cardParts(T('TE-05 Recorder')).id, md('**a**'), personOf('qa-engineer').display, filterCount()]));"""
        for name, argv in found.items():
            with self.subTest(engine=name):
                out, err = run_js(code, argv, ("main", "cards", "markdown", "people", "filters"))
                self.assertIsNone(err, f"{name} {err}")
                self.assertEqual(out, ["TE-05", "<p><strong>a</strong></p>", "Priya", 0])

    def test_every_engine_fails_a_run_that_leaves_a_rejection_unhandled(self):
        """TKT-261: node exits 1 on a promise rejection nobody handled, jsc exits 0. A test that left one behind
        passed on macOS and failed on Linux, so jsc reports it too (tests/ui/stubs.js) and run_js fails on it.
        qjs is left out: nothing here runs it, and how it reports one differs between its versions."""
        found = {name: argv for name in ("jsc", "node") if (argv := engine_argv(name))}
        if not found:
            self.skipTest("neither jsc nor node found")
        late = "const f = async () => { await null; throw new Error('nobody waits for this'); };"
        for name, argv in found.items():
            with self.subTest(engine=name, case="unhandled"):
                out, err = run_js(late + " f(); print(JSON.stringify('printed'));", argv, ())
                self.assertIsNone(out, f"{name} let an unhandled rejection pass")
                self.assertIn("nobody waits for this", err)
            with self.subTest(engine=name, case="handled"):
                out, err = run_js(late + " f().catch(() => {}); print(JSON.stringify('printed'));", argv, ())
                self.assertEqual((out, err), ("printed", None))

    def test_every_engine_has_a_console(self):
        """TKT-261: jsc has none, so alertErr's console.error threw there and the code after it never ran, on
        macOS only. The stub's console.error goes to stderr and leaves the printed result alone."""
        found = {name: argv for name in MODULE_FLAGS if (argv := engine_argv(name))}
        if not found:
            self.skipTest("no JavaScript shell found")
        code = "console.error('to stderr'); console.warn('too'); alertErr(new Error('shown')); print(JSON.stringify('after'));"
        for name, argv in found.items():
            with self.subTest(engine=name):
                self.assertEqual(run_js(code, argv, ("util",)), ("after", None), name)


class CardTests(UiLogicTestCase):
    """TKT-19: calmer cards (cards.js)."""
    MODULES = ("cards",)

    def test_title_ids(self):
        out = self.js(r"""print(JSON.stringify([
          'TE-05 Screenshot recorder', 'E2 Setup & Capture', 'ADR-B Baseline ADRs', '[LL-006] Legal pages',
          'US-007 / TE-06 Guided ROI', 'MVP: board', 'Release plan', '[LL-006 Unpaired', 'Sprint 1 plan'
        ].map(t => { const c = cardParts(T(t)); return [c.id, c.rest]; })));""")
        self.assertEqual(out, [["TE-05", "Screenshot recorder"], ["E2", "Setup & Capture"],
                               ["ADR-B", "Baseline ADRs"], ["LL-006", "Legal pages"], ["US-007", "/ TE-06 Guided ROI"],
                               [None, "MVP: board"], [None, "Release plan"], [None, "[LL-006 Unpaired"],
                               [None, "Sprint 1 plan"]])

    def test_points_and_comment_badge(self):
        out = self.js(r"""
          localStorage.getItem = k => k === 'lesto.seen.DEMO' ? '2026-11-06T10:00:00Z' : null;  // last looked at the feed
          state.freshKeys = new Set(['DEMO-2']);
          const a = T('Plain', ['sp:5'], { key: 'DEMO-1', status: 'backlog', comment_count: 3, last_comment_at: '2026-11-06T09:00:00Z' });
          const b = T('Fresh', [], { key: 'DEMO-2', status: 'backlog', comment_count: 1, last_comment_at: '2026-11-06T11:00:00Z' });
          const c = T('None', [], { key: 'DEMO-3', status: 'backlog', comment_count: 0 });
          print(JSON.stringify([cardHtml(a), cardHtml(b), cardHtml(c)]));""")
        self.assertIn(">5 pt</span>", out[0])
        self.assertIn('title="3 comments"', out[0])
        self.assertNotIn("cmts new", out[0])
        self.assertIn('class="cmts new" title="1 comment, new since you last looked"', out[1])
        self.assertNotIn("cmts", out[2])

    def test_labels_deduped_grouped_and_capped(self):
        out = self.js(r"""
          const strip = h => h.replace(/<[^>]+>/g, '');
          const c = cardParts(T('TE-05 Screenshot/session recorder', ['TE-05', 'qa', 'enabler', 'M0', 'v0.1', 'sp:5', 'tools', 'later']));
          const d = cardParts(T('US-007 / TE-06 Guided ROI', ['TE-06', 'ui']));
          const e = cardParts(T('Plain', ['a', 'b', 'c']));
          print(JSON.stringify({ c: c.chips.map(strip), pts: c.points, d: d.chips.map(strip), e: e.chips.map(strip),
                                 title: c.chips.at(-1).match(/title="([^"]*)"/)[1] }));""")
        self.assertEqual(out["c"], ["M0 · v0.1", "qa", "+3"])  # milestone + one label, then +N; the ID and sp:5 are not chips
        self.assertEqual(out["title"], "enabler, tools, later")
        self.assertEqual(out["pts"], "5")
        self.assertEqual(out["d"], ["ui"])  # TE-06 is already in the title
        self.assertEqual(out["e"], ["a", "b", "c"])  # exactly the budget: no "+N"

    def test_card_html_escapes(self):
        out = self.js(r"""print(JSON.stringify(cardHtml(T('<b>x</b> E2', ['<i>']))));""")
        self.assertNotIn("<b>", out)
        self.assertNotIn("<i>", out)


class EpicTests(UiLogicTestCase):
    """TKT-23: epic progress, hidden epic cards, epic filter, parent tag."""
    MODULES = ("board", "cards", "filters")

    def test_epics(self):
        out = self.js(r"""
          const all = [T('E2 Setup', [], { key: 'DEMO-3', type: 'epic', status: 'in_progress' }),
                       T('Release plan & milestones for v1', [], { key: 'DEMO-96', type: 'epic', status: 'backlog' }),
                       T('a', [], { key: 'DEMO-33', parent: 'DEMO-3', status: 'done' }),
                       T('b', [], { key: 'DEMO-34', parent: 'DEMO-3', status: 'backlog' }),
                       T('c', [], { key: 'DEMO-35', parent: 'DEMO-3', status: 'released' }),
                       T('d', [], { key: 'DEMO-50', status: 'backlog' })].map(t => ({ description: '', ...t }));
          state.epicIndex = buildEpicIndex(all);
          const e = state.epicIndex.get('DEMO-3');
          const hidden = all.filter(visible).map(t => t.key);
          state.filter.epic = 'DEMO-3';
          const filtered = all.filter(visible).map(t => t.key);
          print(JSON.stringify({ progress: [e.done, e.total, e.id], short: epicShort(state.epicIndex.get('DEMO-96')), hidden, filtered,
                                 tag: /class="etag"[^>]*>◆ E2</.test(cardHtml(all[2])) }));""")
        self.assertEqual(out["progress"], [2, 3, "E2"])
        self.assertEqual(out["short"], "Release plan & mi…")
        self.assertEqual(out["hidden"], ["DEMO-33", "DEMO-34", "DEMO-35", "DEMO-50"])  # epic cards hidden by default
        self.assertEqual(out["filtered"], ["DEMO-3", "DEMO-33", "DEMO-34", "DEMO-35"])  # the epic shows while filtering on it
        self.assertTrue(out["tag"])

    def test_strip_names_order_and_done_fold(self):
        out = self.js(r"""
          const tk = (key, title, extra = {}) => ({ ...T(title, [], { key, ...extra }), description: '' });
          const all = [tk('DEMO-1', 'E0 Foundations', { type: 'epic', status: 'in_progress' }), tk('DEMO-2', 'E1 Risk spikes', { type: 'epic', status: 'backlog' }),
                       tk('DEMO-3', 'E2 Setup & Capture of the whole table', { type: 'epic', status: 'backlog' }), tk('DEMO-4', 'Later / Icebox', { type: 'epic', status: 'backlog' }),
                       tk('DEMO-5', 'E3 Old', { type: 'epic', status: 'done' }),
                       tk('DEMO-10', 'x', { parent: 'DEMO-2', status: 'in_review' }), tk('DEMO-11', 'y', { parent: 'DEMO-1', status: 'done' })];
          state.epicIndex = buildEpicIndex(all); state.filter.epic = '';
          const strip = () => [...epicsHtml().matchAll(/class="eid">(.*?)<\/span>\s*<span class="ebar"/g)].map(m => m[1].replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim());
          const folded = strip(), hasDone = epicsHtml().includes('Done (2)');
          state.epicsShowDone = true;
          print(JSON.stringify({ folded, hasDone, open: strip() }));""")
        self.assertEqual(out["folded"], ["E1 Risk spikes", "E2 Setup &amp; Capture o…", "Later / Icebox"])  # in flight first, finished folded
        self.assertTrue(out["hasDone"])  # E0 (all children done) and E3 (status done)
        self.assertEqual(out["open"][-2:], ["E0 Foundations", "E3 Old"])


class LabelFilterTests(UiLogicTestCase):
    """TKT-21: multi-label AND filter (case-insensitive) and the picker's list (filters.js)."""
    MODULES = ("filters",)

    def test_filter_and_picker(self):
        out = self.js(r"""
          const a = { description: '', ...T('a', ['Later', 'qa']) }, b = { description: '', ...T('b', ['later']) },
                c = { description: '', ...T('c', ['qa'], { blocked: true }) };
          state.filter.labels = ['later']; const one = [a, b, c].filter(matches).map(t => t.title);
          state.filter.labels = ['LATER', 'qa']; const and = [a, b, c].filter(matches).map(t => t.title);
          state.filter.labels = []; state.filter.blocked = true; const blocked = [a, b, c].filter(matches).map(t => t.title);
          state.filter.blocked = false;
          state.boardLabels = [{ label: 'v0.1', count: 5 }, { label: 'qa', count: 2 }, { label: 'once', count: 1 }, { label: 'pick', count: 1 }];
          state.filter.labels = ['pick'];
          const def = pickerRows(''), q = pickerRows('ONC');
          const btn = [labelButtonText()]; state.filter.labels = ['a', 'b']; btn.push(labelButtonText()); state.filter.labels = []; state.filter.blocked = true; btn.push(labelButtonText());
          print(JSON.stringify({ one, and, blocked, def: [def.rows.map(r => r.label), def.hiddenSingles], q: q.rows.map(r => r.label), btn }));""")
        self.assertEqual(out["one"], ["a", "b"])
        self.assertEqual(out["and"], ["a"])
        self.assertEqual(out["blocked"], ["c"])
        self.assertEqual(out["def"], [["pick", "v0.1", "qa"], 1])  # selected first; single-use hidden until searched
        self.assertEqual(out["q"], ["once"])
        self.assertEqual(out["btn"], ["pick", "Labels (2)", "⛔ Blocked"])

    def test_filter_count_for_folded_toolbar(self):
        """TKT-22: the "Filters (n)" button counts what the folded popover holds."""
        out = self.js(r"""const a = filterCount(); state.filter.type = 'bug'; state.filter.assignee = 'x'; state.filter.labels = ['a', 'b'];
          state.filter.blocked = true; state.filter.q = 'ignored: search stays visible'; print(JSON.stringify([a, filterCount()]));""")
        self.assertEqual(out, [0, 5])


class AvatarTests(UiLogicTestCase):
    """TKT-20: unique avatar labels and distinct colours within a project (faces.js)."""
    MODULES = ("faces",)

    def test_demo_names(self):
        out = self.js(r"""
          const names = ['project-manager', 'senior-developer-b', 'senior-developer-a', 'business-owner', 'software-architect',
                         'qa-automation-engineer', 'qa-manual-engineer', 'Ann Lee', 'Al Lu'];
          const idx = buildAvatars(names), again = buildAvatars([...names].reverse());
          print(JSON.stringify({ labels: Object.fromEntries(names.map(n => [n, idx.get(n).label])),
                                 colors: new Set(names.map(n => idx.get(n).color)).size,
                                 stable: names.every(n => idx.get(n).color === again.get(n).color) }));""")
        self.assertEqual(out["labels"], {"project-manager": "PM", "senior-developer-b": "SDb", "senior-developer-a": "SDa",
                                         "business-owner": "BO", "software-architect": "SA", "qa-automation-engineer": "QA",
                                         "qa-manual-engineer": "QM", "Ann Lee": "AL2", "Al Lu": "AL1"})
        self.assertEqual(out["colors"], 9)  # all distinct
        self.assertTrue(out["stable"])  # independent of input order


class PeopleTests(UiLogicTestCase):
    """TKT-26, TKT-33: who someone is, from the name and the agent files (people.js)."""
    MODULES = ("people",)

    def test_roles_from_names(self):
        out = self.js(r"""
          const n = ['qa-automation-engineer', 'qa-manual-engineer', 'qa-engineer', 'frontend-developer', 'backend-developer',
                     'fullstack-developer', 'ba', 'business-analyst', 'business-owner', 'project-manager', 'senior-uiux-designer',
                     'software-architect', 'sre-engineer', 'database-admin', 'senior-developer-a', 'claude', 'robin', 'web'];
          print(JSON.stringify(n.map(x => roleOf(x)[0])));""")
        self.assertEqual(out, ["qa-auto", "qa", "qa", "front", "back", "full", "ba", "ba", "owner", "pm", "design",
                               "arch", "sre", "dba", "dev", "ai", "person", "person"])

    def test_speaker_from_signature(self):
        out = self.js(r"""
          const people = { 'backend-developer': { name: 'Marcus' }, 'fullstack-developer': { name: 'Jennifer' },
                           'senior-developer-a': { name: 'Jennifer', alias: 'Dev A' }, 'software-architect': { name: 'Albert', alias: 'Architect' },
                           'qa-automation-engineer': { name: 'Quinn', alias: 'QA Automation' }, 'business-analyst': { name: 'Ben', alias: 'BA' } };
          const cases = [['claude', 'Marcus (backend-developer), 2026-11-06: review'], ['claude', 'fullstack-developer, 2026-11-06: done'],
                         ['claude', '**Dev A review of SP-08: APPROVE.**'], ['claude', 'Architect: Dev A findings fixed'],
                         ['claude', '**QA Automation: PASS.'], ['claude', 'Benchmark results are in'], ['claude', 'Done. Merged to main'],
                         ['software-architect', 'Dev A asked me'], ['robin', 'Looks good']];
          print(JSON.stringify({ who: cases.map(([a, b]) => speaker(a, b, people)),
                                 html: whoHtml('backend-developer', people, '?') }));""", modules=("people", "faces"))
        self.assertEqual(out["who"], ["backend-developer", "fullstack-developer", "senior-developer-a", "software-architect",
                                      "qa-automation-engineer", "claude", "claude", "software-architect", "robin"])
        self.assertIn(">Marcus</span>", out["html"])
        self.assertIn('width="20"', out["html"])


class FaceTests(UiLogicTestCase):
    """TKT-26: drawn faces; teammates with the same role never look alike (faces.js)."""
    MODULES = ("faces",)

    def test_teammates_differ_and_stable(self):
        out = self.js(r"""
          const team = ['qa-engineer-1', 'qa-engineer-2', 'qa-engineer-3', 'qa-engineer-4', 'qa-engineer-5', 'senior-developer-a', 'senior-developer-b'];
          const a = buildAvatars(team), b = buildAvatars([...team].reverse());
          const look = f => [f.style, f.hair].join('/');
          print(JSON.stringify({
            qaLooks: new Set(team.slice(0, 5).map(n => look(a.get(n).face))).size,
            devLooks: new Set(team.slice(5).map(n => look(a.get(n).face))).size,
            backdrops: new Set(team.map(n => a.get(n).face.bg)).size,
            stable: team.every(n => JSON.stringify(a.get(n).face) === JSON.stringify(b.get(n).face)),
          }));""")
        self.assertEqual(out, {"qaLooks": 5, "devLooks": 2, "backdrops": 7, "stable": True})

    def test_avatar_markup(self):
        out = self.js(r"""
          state.avatarIndex = buildAvatars(['qa-manual-engineer', 'a<b']);
          const card = avatarHtml('qa-manual-engineer'), big = avatarHtml('qa-manual-engineer', 32), odd = avatarHtml('a<b');
          const sym = faceSymbol('x', state.avatarIndex.get('qa-manual-engineer').face);
          print(JSON.stringify({ card, big, odd, sym: sym.slice(0, 40), sameId: avatarHtml('qa-manual-engineer').includes(card.match(/#fc\d+/)[0]) }));""")
        self.assertIn('width="24"', out["card"])
        self.assertIn("qa-manual-engineer · QA manual", out["card"])
        self.assertNotIn("#fb-", out["card"])  # no badge at card size
        self.assertIn('href="#fb-qa"', out["big"])  # badge from 30px
        self.assertNotIn("<b", out["odd"].replace("<title>", ""))  # names are escaped
        self.assertTrue(out["sym"].startswith('<symbol id="x" viewBox="0 0 40 40">'))
        self.assertTrue(out["sameId"])  # one drawing per person, reused

    def test_hover_portrait(self):
        out = self.js(r"""
          state.boardData = { columns: [{ tickets: [
            { key: 'DEMO-7', assignee: 'senior-developer-a', status: 'in_review', status_since: '2026-11-05T10:00:00Z' },
            { key: 'DEMO-9', assignee: 'senior-developer-a', status: 'in_progress', status_since: '2026-11-06T10:00:00Z' },
            { key: 'DEMO-2', assignee: 'senior-developer-a', status: 'backlog' },
            { key: 'DEMO-3', assignee: 'senior-developer-a', status: 'done' }, { key: 'DEMO-4', assignee: 'senior-developer-b', status: 'in_test' }] }] };
          state.avatarIndex = buildAvatars(['senior-developer-a', 'senior-developer-b']);
          const plain = faceCardHtml('senior-developer-a');
          state.PEOPLE = { 'senior-developer-a': { name: 'Jennifer', alias: 'Dev A' } }; state.PHOTOS = new Set(['jennifer']);
          print(JSON.stringify({ plain, photo: faceCardHtml('senior-developer-a') }));""")
        plain = out["plain"]
        self.assertIn('width="56"', plain)
        self.assertIn('href="#fb-dev"', plain)  # badge at portrait size
        self.assertIn("<b>senior-developer-a</b>", plain)
        self.assertIn("<span>Developer</span>", plain)
        self.assertIn('class="fc-meta">SDa<', plain)
        self.assertIn("<b>3</b> open</span><span><b>2</b> in flight</span><span><b>1</b> done", plain)
        self.assertIn("Now on <code>DEMO-9</code> · In Progress", plain)  # the most recently moved in-flight ticket
        self.assertIn('<img class="fc-bust" src="/static/faces/jennifer-bust.jpg"', out["photo"])  # a photo shows the bust
        self.assertIn("<b>Jennifer</b><span>Developer · Dev A</span>", out["photo"])

    def test_small_faces_use_light_backdrop(self):
        out = self.js(r"""
          state.avatarIndex = buildAvatars(['sre-engineer']);
          const id = h => h.match(/href="#(fc\d+)"/)[1];
          const f = state.avatarIndex.get('sre-engineer').face;
          print(JSON.stringify({ small: id(avatarHtml('sre-engineer', 24)), feed: id(avatarHtml('sre-engineer', 20)), big: id(avatarHtml('sre-engineer', 32)),
                                 vgLight: faceSymbol('a', f, true).includes('stop-opacity="0.12"'), vgDark: faceSymbol('b', f).includes('stop-opacity="0.45"') }));""")
        self.assertEqual(out["small"], out["feed"])
        self.assertNotEqual(out["small"], out["big"])
        self.assertTrue(out["vgLight"] and out["vgDark"])

    def test_teammates_differ_within_a_look(self):
        out = self.js(r"""
          state.PEOPLE = Object.fromEntries(['a', 'b', 'c', 'd', 'e', 'f'].map(x => ['qa-engineer-' + x, { name: 'Maria' }]));
          const idx = buildAvatars(Object.keys(state.PEOPLE));
          const fs = Object.keys(state.PEOPLE).map(n => idx.get(n).face);
          print(JSON.stringify({ looks: new Set(fs.map(f => FACE_STYLES[f.style] + f.hair)).size, styles: [...new Set(fs.map(f => FACE_STYLES[f.style]))] }));""")
        self.assertEqual(out["looks"], 6)
        self.assertTrue(set(out["styles"]) <= {"long", "bun", "pony", "curly"})

    def test_initials_setting(self):
        out = self.js(r"""
          localStorage.getItem = k => k === 'lesto.avatars' ? 'initials' : null;
          state.avatarIndex = buildAvatars(['senior-developer-a', 'senior-developer-b']);
          print(JSON.stringify(avatarHtml('senior-developer-a')));""")
        self.assertIn('class="avatar', out)
        self.assertIn(">SDa<", out)

    def test_looks_match_names(self):
        out = self.js(r"""
          state.PEOPLE = { 'sre-engineer': { name: 'Viktor' }, 'qa-engineer': { name: 'Priya' }, 'qa-automation-engineer': { name: 'Quinn' },
                     'database-admin': { name: 'Lena', look: 'masculine' } };
          const names = [...Object.keys(state.PEOPLE), 'robin'];
          const many = n => Array.from({ length: 40 }, (_, i) => faceTraits(n + i, lookOf(n))).map(f => [FACE_STYLES[f.style], f.beard]);
          const idx = buildAvatars(names);
          print(JSON.stringify({
            looks: names.map(n => lookOf(n)),
            built: names.map(n => idx.get(n).face.look),
            feminineHair: [...new Set(many('qa-engineer').map(x => x[0]))].sort(), feminineBeard: many('qa-engineer').some(x => x[1]),
            masculineHair: [...new Set(many('sre-engineer').map(x => x[0]))].sort(), masculineBeard: many('sre-engineer').some(x => x[1]),
            neutralBeard: many('qa-automation-engineer').some(x => x[1]),
          }));""", modules=("people", "faces"))
        self.assertEqual(out["looks"], ["masculine", "feminine", "neutral", "masculine", "neutral"])  # file override wins; Quinn and real people neutral
        self.assertEqual(out["built"], out["looks"])
        self.assertFalse(out["feminineBeard"])
        self.assertNotIn("buzz", out["feminineHair"]); self.assertNotIn("bald", out["feminineHair"])
        self.assertTrue(out["masculineBeard"])
        self.assertEqual(set(out["masculineHair"]) & {"long", "bun", "pony"}, set())
        self.assertFalse(out["neutralBeard"])

    def test_named_agents(self):
        out = self.js(r"""
          const names = ['Maya (qa-manual-engineer)', 'Ann Lee', 'claude', 'senior-developer-a', 'Devon'];
          state.avatarIndex = buildAvatars(names);
          print(JSON.stringify({
            people: names.map(n => { const p = personOf(n); return [p.role[0], p.display]; }),
            labels: names.map(n => state.avatarIndex.get(n).label),
            cards: names.map(n => (assigneeHtml(n).match(/class="aname">([^<]*)</) || [])[1] || null),
            hover: faceCardHtml('Maya (qa-manual-engineer)').match(/<b>([^<]*)<\/b><span>([^<]*)</).slice(1),
          }));""", modules=("people", "faces", "cards"))
        self.assertEqual(out["people"], [["qa", "Maya"], ["person", "Ann Lee"], ["ai", "claude"], ["dev", ""], ["person", "Devon"]])
        self.assertEqual(out["labels"], ["M", "AL", "C", "SD", "D"])  # initials from the name, not "(qa..."
        self.assertEqual(out["cards"], ["Maya", "Ann Lee", "claude", None, "Devon"])  # role slugs stay face-only
        self.assertEqual(out["hover"], ["Maya", "QA manual"])

    def test_agent_names_from_board(self):
        out = self.js(r"""
          state.PEOPLE = { 'senior-developer-a': { name: 'Jennifer' }, 'qa-manual-engineer': { name: 'Maya' } };
          state.avatarIndex = buildAvatars(['senior-developer-a', 'qa-manual-engineer', 'business-owner']);
          state.boardData = { columns: [{ tickets: [{ assignee: 'senior-developer-a', status: 'in_review' }] }] };
          print(JSON.stringify({
            cards: ['senior-developer-a', 'qa-manual-engineer', 'business-owner'].map(n => (assigneeHtml(n).match(/class="aname">([^<]*)</) || [])[1] || null),
            role: personOf('qa-manual-engineer').role[0],
            hover: faceCardHtml('senior-developer-a').replace(/\s+/g, ' ').match(/<b>([^<]*)<\/b><span>([^<]*)<\/span> <span class="fc-meta">([^<]*)</).slice(1),
            html: faceCardHtml('senior-developer-a'),
          }));""", modules=("people", "faces", "cards"))
        self.assertEqual(out["cards"], ["Jennifer", "Maya", None])  # no agent file for business-owner: face only
        self.assertEqual(out["role"], "qa")
        self.assertEqual(out["hover"], ["Jennifer", "Developer", "senior-developer-a"])
        self.assertIn("<b>1</b> open</span><span><b>1</b> in flight</span>", out["html"])


class SettingsTests(UiLogicTestCase):
    """TKT-99, TKT-133: per-browser settings (settings.js) as the features read them."""
    MODULES = ("settings", "faces")

    def test_every_key_is_named_in_settings_js(self):
        """TKT-133: only settings.js touches localStorage, and every other module names its key through KEYS, so a
        rename (like TKT-99's baton.* -> lesto.*) happens in one place."""
        scripts = [BOOT, *sorted(JS_DIR.glob("*.js"))]
        for path in scripts:
            if path.name == "settings.js":
                continue
            with self.subTest(path.name):
                text = path.read_text()
                self.assertNotIn("localStorage", text)
                for call in re.findall(r"pref(?:Get|Set)\(([^,)]*)", text):
                    self.assertRegex(call, r"^KEYS\.\w+\(", call)
        out = self.js(r"""print(JSON.stringify(Object.fromEntries(Object.entries(KEYS).map(([k, f]) => [k, f('DEMO')]))));""")
        self.assertEqual(out, {"avatars": "avatars", "collapsed": "collapsed.DEMO", "compact": "compact.DEMO",
                               "showEpics": "showEpics.DEMO", "bsort": "bsort.DEMO", "relopen": "relopen.DEMO",
                               "seen": "seen.DEMO", "showArchived": "showArchived", "guide": "guide",
                               "snippetCopied": "snippetCopied.DEMO"})

    def test_settings_saved_under_the_old_baton_prefix_are_kept(self):
        """TKT-99: settings move from 'baton.*' to 'lesto.*' keys; old values are read and copied over once."""
        out = self.js(r"""
          const store = { 'baton.avatars': 'initials', 'baton.compact.DEMO': '1', 'baton.bsort.DEMO': 'priority',
                          'lesto.bsort.DEMO': 'updated', 'baton.seen.DEMO': '2026-11-01T00:00:00Z' };
          localStorage.getItem = k => k in store ? store[k] : null;
          localStorage.setItem = (k, v) => { store[k] = String(v); };
          const r = { faces: useFaces(), compact: compactSetting(), sort: backlogSort(), seen: getSeen(),
                      epics: showEpicsSetting() };
          setSeen('2026-11-11T00:00:00Z');
          prefSet('compact.DEMO', '0');
          r.store = store;
          localStorage.getItem = () => { throw new Error('blocked'); };  // private mode: defaults, no exceptions
          r.blocked = { faces: useFaces(), sort: backlogSort() };
          print(JSON.stringify(r));""")
        self.assertEqual([out[k] for k in ("faces", "compact", "sort", "seen", "epics")],
                         [False, True, "updated", "2026-11-01T00:00:00Z", False])  # new key wins over old
        self.assertEqual(out["store"]["lesto.avatars"], "initials")  # copied on first read
        self.assertEqual(out["store"]["lesto.seen.DEMO"], "2026-11-11T00:00:00Z")
        self.assertEqual(out["store"]["lesto.compact.DEMO"], "0")
        self.assertEqual(out["store"]["baton.compact.DEMO"], "1")  # old keys are left alone (rollback-safe)
        self.assertNotIn("lesto.showEpics.DEMO", out["store"])  # nothing invented for unset settings
        self.assertEqual(out["blocked"], {"faces": True, "sort": "manual"})


class DialogTests(UiLogicTestCase):
    """TKT-27: comment box first, newest comments first, history folded into one line (ticket-dialog.js)."""
    MODULES = ("ticket-dialog",)

    def test_comments_section(self):
        out = self.js(r"""
          state.projects = [{ key: 'DEMO', people: { 'senior-developer-a': { name: 'Jennifer', alias: 'Dev A' } } }];
          const by = agent => ({ principal: 'local', agent });  // v1 attribution (TKT-106)
          const t = { key: 'DEMO-1', comments: [{ author: by('claude'), body: 'alpha-one', created_at: '2026-11-05T10:00:00Z' },
                                               { author: by('claude'), body: '**Dev A** beta-two', created_at: '2026-11-05T11:00:00Z' }],
                      history: [{ field: 'created', old: null, new: 'backlog', actor: by('project-manager'), created_at: '2026-11-05T09:00:00Z' },
                                { field: 'status', old: 'backlog', new: 'in_review', actor: by('senior-developer-a'), created_at: '2026-11-05T12:00:00Z' }] };
          const h = commentsHtml(t);
          print(JSON.stringify({ composer: h.indexOf('name="comment"'), first: h.indexOf('alpha-one'), second: h.indexOf('beta-two'),
                                 summary: h.match(/<summary>([\s\S]*?)<\/summary>/)[1].replace(/<[^>]+>/g, '').replace(/\s+/g, ' ').trim(),
                                 count: h.includes('2 · newest first'), empty: commentsHtml({ key: 'DEMO-2', comments: [], history: [] }).includes('<details') }));""")
        self.assertLess(out["composer"], out["second"])  # the box comes before every comment
        self.assertLess(out["second"], out["first"])  # newest first
        self.assertRegex(out["summary"], r"^History · 2 changes · last \S+ ago: Jennifer: Backlog → In Review$")
        self.assertTrue(out["count"])
        self.assertFalse(out["empty"])

    def test_assignee_picker_shows_names(self):
        out = self.js(r"""
          state.current = 'DEMO'; state.projects = [{ key: 'DEMO', people: { 'senior-developer-a': { name: 'Jennifer' }, 'qa-automation-engineer': { name: 'Quinn' } } }];
          state.PEOPLE = state.projects[0].people;
          state.boardData = { columns: [{ tickets: [{ assignee: 'business-owner' }, { assignee: 'senior-developer-a' }] }] };
          state.avatarIndex = buildAvatars(['business-owner', 'senior-developer-a']);
          const html = assigneeField('senior-developer-a', 'DEMO-5');
          print(JSON.stringify({ opts: [...html.matchAll(/<option value="([^"]*)"\s*( selected)?>([^<]*)</g)].map(m => [m[1], m[3], !!m[2]]),
                                 free: assigneeField('', 'DEMO-5', true).includes('<input name="assignee"'),
                                 intl: typeof Intl === 'object' }));""", modules=("ticket-dialog", "faces"))
        expected = [["", "Unassigned", False], ["business-owner", "business-owner", False],
                    ["senior-developer-a", "Jennifer · senior-developer-a", True],
                    ["qa-automation-engineer", "Quinn · qa-automation-engineer", False], ["__other__", "Other…", False]]
        if out["intl"]:
            self.assertEqual(out["opts"], expected)  # sorted by label as browsers' localeCompare does, case-insensitively
        else:  # QuickJS has no Intl: its localeCompare orders by code unit, capitals first
            self.assertEqual(sorted(out["opts"]), sorted(expected))
        self.assertTrue(out["free"])


class SearchTests(UiLogicTestCase):
    """TKT-31: search finds people by agent name and role name; '@name' matches the assignee only (filters.js)."""
    MODULES = ("filters",)

    def test_people_search(self):
        out = self.js(r"""
          state.PEOPLE = { 'senior-developer-a': { name: 'Jennifer' }, 'senior-developer-b': { name: 'David' } };
          const tk = [T('Card templates', [], { key: 'DEMO-1', assignee: 'senior-developer-a', description: '' }),
                      T('Ask Jennifer about OCR', [], { key: 'DEMO-2', assignee: 'senior-developer-b', description: '' }),
                      T('Unassigned', [], { key: 'DEMO-3', description: '' })];
          const run = q => { state.filter.q = q; return tk.filter(matches).map(t => t.key); };
          print(JSON.stringify({ name: run('jennifer'), role: run('senior-developer-b'), at: run('@jen'), atRole: run('@senior-developer-b'), atNone: run('@zed'), bare: run('@') }));""")
        self.assertEqual(out["name"], ["DEMO-1", "DEMO-2"])  # assignee name, plus the title that mentions her
        self.assertEqual(out["role"], ["DEMO-2"])
        self.assertEqual(out["at"], ["DEMO-1"])  # assignee only
        self.assertEqual(out["atRole"], ["DEMO-2"])
        self.assertEqual(out["atNone"], [])
        self.assertEqual(out["bare"], ["DEMO-1", "DEMO-2", "DEMO-3"])  # just "@" filters nothing yet


class BacklogTests(UiLogicTestCase):
    """TKT-32: Backlog sorts and groups, Later/Icebox folds to the bottom (board.js)."""
    MODULES = ("board",)

    def test_sort_group_and_later(self):
        out = self.js(r"""
          const tk = (key, extra) => ({ ...T(key, [], { key, description: '', status: 'backlog', ...extra }) });
          const all = [tk('DEMO-1', { type: 'epic', title: 'E0 Foundations' }), tk('DEMO-2', { type: 'epic', title: 'Later / Icebox' }),
                       tk('DEMO-10', { priority: 'low', position: 1, created_at: '2026-11-03', parent: 'DEMO-1' }),
                       tk('DEMO-11', { priority: 'highest', position: 2, created_at: '2026-11-05' }),
                       tk('DEMO-12', { priority: 'high', position: 3, created_at: '2026-11-01', parent: 'DEMO-1' }),
                       tk('DEMO-13', { priority: 'high', position: 4, created_at: '2026-11-02', parent: 'DEMO-2' }),
                       tk('DEMO-14', { priority: 'medium', position: 5, created_at: '2026-11-04', labels: ['someday'] })];
          state.epicIndex = buildEpicIndex(all);
          const ts = all.filter(t => t.type !== 'epic');
          const keys = h => [...h.matchAll(/data-key="([^"]+)"/g)].map(m => m[1]);
          let mode = 'manual'; localStorage.getItem = k => k === 'lesto.bsort.DEMO' ? mode : null;
          const r = {};
          for (const m of ['manual', 'priority', 'age', 'epic']) { mode = m; r[m] = keys(backlogHtml(ts)); }
          mode = 'epic'; r.groups = [...backlogHtml(ts).matchAll(/class="ghost bg-h"[^>]*>([^<]*)<span class="n">(\d+)/g)].map(x => [x[1].trim(), +x[2]]);
          state.laterOpen = true; mode = 'manual'; r.open = keys(backlogHtml(ts));
          print(JSON.stringify(r));""")
        self.assertEqual(out["manual"], ["DEMO-10", "DEMO-11", "DEMO-12"])  # Later / Icebox folded away
        self.assertEqual(out["priority"], ["DEMO-11", "DEMO-12", "DEMO-10"])
        self.assertEqual(out["age"], ["DEMO-12", "DEMO-10", "DEMO-11"])
        self.assertEqual(out["epic"], ["DEMO-10", "DEMO-12", "DEMO-11"])
        self.assertEqual(out["groups"], [["▾ ◆ E0 Foundations", 2], ["▾ No epic", 1], ["▸ Later / Icebox", 2]])
        self.assertEqual(out["open"], ["DEMO-10", "DEMO-11", "DEMO-12", "DEMO-13", "DEMO-14"])


class PhotoTests(UiLogicTestCase):
    """Portrait photos (people.js photoOf) and where faces show them (faces.js)."""
    MODULES = ("people", "faces")

    def test_photo_per_person_and_cross_project_names(self):
        """A person with a portrait gets the photo; a role unnamed here borrows the name another project gives it."""
        out = self.js(r"""
          state.PHOTOS = new Set(['greg', 'quinn', 'ann-lee']);
          state.PEOPLE_ANY = { 'business-owner': { name: 'Greg' }, 'sre-engineer': { name: 'Viktor' } };
          const demo = { 'qa-automation-engineer': { name: 'Quinn' } };
          print(JSON.stringify([
            photoOf('qa-automation-engineer', demo), photoOf('business-owner', demo), personOf('business-owner', demo).display,
            photoOf('sre-engineer', demo), photoOf('Ann Lee'), photoOf('Maya (qa-manual-engineer)'), photoOf('claude'),
            /<image href="\/static\/faces\/greg.jpg"/.test(avatarHtml('business-owner', 24, false, demo)),
            /<image/.test(avatarHtml('sre-engineer', 24, false, demo)),
            Object.keys(demo).length]));""")
        self.assertEqual(out, ["quinn", "greg", "Greg", None, "ann-lee", None, None, True, False, 1])

    def test_no_photos_draws_generated_faces(self):
        """TKT-59: a build without portraits (/api/meta photos: []) draws every face and never asks for a JPG."""
        out = self.js(r"""
          state.PHOTOS = new Set([]);
          state.PEOPLE = { 'senior-developer-a': { name: 'Jennifer' }, 'business-owner': { name: 'Greg' } };
          const names = ['senior-developer-a', 'business-owner', 'claude', 'Maya (qa-manual-engineer)', 'Ann Lee'];
          const html = names.map(n => avatarHtml(n, 40) + faceCardHtml(n) + bustCard(n)).join('');
          print(JSON.stringify([names.map(n => photoOf(n)), /static\/faces|<img|<image/.test(html),
            (html.match(/<svg class="face"/g) || []).length]));""")
        self.assertEqual(out, [[None] * 5, False, 10])


class ActorTests(UiLogicTestCase):
    MODULES = ("ticket-dialog", "feed", "people")

    def test_status_change_by_agent_shows_name(self):
        """TKT-33: a move stored under a role name shows the agent's name, in history and the feed filter."""
        out = self.js(r"""
          const people = { 'senior-developer-a': { name: 'Jennifer' } };
          print(JSON.stringify([
            historyLine({ field: 'status', old: 'in_review', new: 'in_test', actor: { principal: null, agent: 'senior-developer-a' } }, people),
            speaker('senior-developer-a', '', people),
            actorLabel('senior-developer-a', people), actorLabel('claude', people)]));""")
        self.assertTrue(out[0].startswith("Jennifer: "), out[0])
        self.assertEqual(out[1:], ["senior-developer-a", "Jennifer (senior-developer-a)", "claude"])


class WhoIsShownTests(UiLogicTestCase):
    """TKT-320: the page shows the server's `display` ("bob via claude": the signed-in user or the token first, the
    claimed agent name after "via") and, under accounts, takes the face, the filter value and "my own change" from
    the principal, never from the claimed name or from how a comment opens. Without accounts nothing changes."""
    MODULES = ("ticket-dialog", "feed", "people", "faces", "api", "session")
    # What the page of origin/main 9e63888 (before TKT-320) drew for a board without accounts, from TOKEN_FREE
    # below: the comment thread, history lines, names, feed entries, "own" flags and the feed's faces.
    GOLDEN_FILE = ROOT / "tests" / "fixtures" / "who-is-shown-token-free.json"
    TOKEN_FREE = r"""
      const people = { 'senior-developer-a': { name: 'Jennifer', alias: 'Dev A' }, 'qa-engineer': { name: 'Maya' } };
      state.projects = [{ key: 'DEMO', people }]; state.PEOPLE = people; state.PEOPLE_ANY = people; state.current = 'DEMO';
      const by = (principal, agent) => D ? { principal, agent, display: principal === null ? agent : (agent || 'local') } : { principal, agent };
      const when = '2026-11-05T10:00:00Z';
      const authors = [by('local', 'senior-developer-a'), by('local', 'claude'), by('local', 'web'), by('local', null), by(null, 'old-bot'), by(null, null), by('local', 'alice via bob')];
      const t = { key: 'DEMO-1', comments: authors.map((author, i) => ({ id: i, author, body: i === 1 ? '**Maya** says hi' : 'text ' + i, created_at: when })),
                  history: authors.map((actor, i) => ({ id: i, field: 'status', old: 'backlog', new: 'in_review', actor, created_at: when })) };
      const norm = h => h.replace(/<em>[^<]*<\/em>/g, '<em>T</em>').replace(/last [^:]* ago/g, 'last N ago').replace(/<div class="hist">[^·]*·/g, '<div class="hist">T ·');
      const ev = (id, type, data, actor, at = '2026-11-12T10:00:00Z') => ({ id, type, occurred_at: at, project: 'DEMO', subject: { type: 'ticket', key: 'DEMO-4' }, actor, request_id: 'r', data });
      const sum = { key: 'DEMO-4', title: 'Then', status: 'done', type: 'bug', priority: 'high', assignee: null };
      const entries = authors.flatMap((a, i) => eventChanges(ev('a.' + i, 'comment.created', { ticket: sum, comment: { id: i, body: 'c' + i } }, a)));
      print(JSON.stringify({
        comments: norm(commentsHtml(t)),
        history: authors.map(a => historyLine({ field: 'status', old: 'backlog', new: 'done', actor: a }, people)),
        names: authors.map(actorName),
        entries: entries.map(e => [e.ticket, e.title, e.type, e.field, e.old, e.new, e.actor, e.at]),
        own: entries.map(e => isOwnActor(e.actor)),
        who: entries.map(e => whoHtml(speaker(e.actor || '', e.new, people), people, 'someone')),
        created: authors.map(a => actorName(a)),
      }));
    """
    ACCOUNTS = r"""
      const people = { 'senior-developer-a': { name: 'Jennifer', alias: 'Dev A' }, 'qa-engineer': { name: 'Maya' } };
      state.projects = [{ key: 'DEMO', people }]; state.PEOPLE = people; state.PEOPLE_ANY = people; state.current = 'DEMO';
      const by = (principal, agent, display, service) => ({ principal, agent, display, service });
      const spoof = by('bob', 'senior-developer-a', 'bob via senior-developer-a');
      const sum = { key: 'DEMO-4', title: 'Then', status: 'done', type: 'bug', priority: 'high', assignee: null };
      const ev = (id, actor, body, at = '2026-11-12T10:00:00Z') => ({ id, type: 'comment.created', occurred_at: at, project: 'DEMO',
        subject: { type: 'ticket', key: 'DEMO-4' }, actor, request_id: 'r', data: { ticket: sum, comment: { id: 1, body } } });
      const text = h => h.replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
    """

    def test_the_golden_table(self):
        from test_who_is_shown import GOLDEN
        out = self.js(f"const table = {json.dumps(GOLDEN)};" + r"""
          print(JSON.stringify(table.map(([principal, agent, display, service]) => {
            const a = actorOf({ principal, agent, display, service });
            return [actorName({ principal, agent, display, service }), a.label, a.key, a.account, a.token, actorName({ principal, agent })];
          })));""")
        self.assertEqual([row[0] for row in out], [g[2] for g in GOLDEN])
        self.assertEqual([row[1] for row in out], [g[2] for g in GOLDEN])
        # (key, account): a person and a token that names nobody (or a real name) are drawn by the principal; a
        # board without accounts and a service token's agent by the agent's name, as always
        self.assertEqual([row[2:4] for row in out], [
            ["x", False], ["software-architect", False], ["local", False], ["bob", True], ["bob", True], ["Bob", True],
            ["bob", True], ["bob", True], ["qa", False], ["agents", True], ["agents", True], ["agents", True],
            ["agents", True], ["agents", True]])
        self.assertEqual([row[4] for row in out], ["agents" if g[3] else "" for g in GOLDEN])
        # a server from before `display`: the agent, else the principal, as the page always did
        self.assertEqual([row[5] for row in out], [g[1] or g[0] for g in GOLDEN])

    def test_nobody(self):
        out = self.js(r"""print(JSON.stringify([actorOf(null), actorOf(undefined), actorOf({ principal: null, agent: null, display: null }),
          actorOf({ principal: '', agent: '' }), actorOf({ principal: null, agent: null, display: null, service: true })]));""")
        self.assertEqual(out, [{"key": "", "label": "", "account": False, "token": ""}] * 5)

    def test_a_board_on_one_service_token_is_drawn_as_a_board_without_accounts_plus_the_mark(self):
        """The owner's board: every agent writes through the service token `agents` under its role name. The same
        names, faces and agent lookups as before; the only addition is the token mark."""
        golden = json.loads(self.GOLDEN_FILE.read_text())
        # the fixture's page code, with every `local` row written through the token instead
        code = self.TOKEN_FREE.replace(
            "const by = (principal, agent) =>",
            "const by = (p, agent) => p === 'local' && agent ? { principal: 'agents', agent, display: agent, service: true } : orig(p, agent);\n"
            "      const orig = (principal, agent) =>")
        self.assertNotEqual(code, self.TOKEN_FREE)
        out = self.js("const D = true;" + code)
        mark = re.compile(r'<i class="via-token" title="([^"]*)" aria-label="[^"]*"></i>')

        def unmarked(value):
            if isinstance(value, str):
                return mark.sub("", value)
            return ([unmarked(v) for v in value] if isinstance(value, list) else
                    {k: unmarked(v) for k, v in value.items()} if isinstance(value, dict) else value)

        self.assertEqual(unmarked(out), golden)
        # four of the seven authors wrote through the token: their comments, history lines and the summary line
        tips = mark.findall(out["comments"])
        self.assertEqual(len(tips), 4 + 4 + 1)
        self.assertEqual(len(set(tips)), 1)
        self.assertIn("agents", tips[0])
        self.assertEqual(sum(len(mark.findall(line)) for line in out["history"]), 4)
        self.assertEqual(out["own"], golden["own"])

    def test_a_service_token_that_names_a_real_name_or_nobody_is_drawn_as_the_token(self):
        out = self.js(self.ACCOUNTS + r"""
          const rows = [by('agents', 'alice', 'agents via alice', true), by('agents', null, 'agents', true),
                        by('agents', 'senior-developer-a', 'senior-developer-a', true), by('agents', 'agents via x', 'agents via x', true)];
          const t = { key: 'DEMO-1', comments: rows.map((author, id) => ({ id, author, body: 'Maya (qa-engineer), x', created_at: '2026-11-05T10:00:00Z' })), history: [] };
          const h = commentsHtml(t).split('<div class="comment">').slice(1).reverse();
          const list = rows.map((a, i) => ev('a.' + i, a, 'x', '2026-11-12T10:0' + (9 - i) + ':00Z')).flatMap(eventChanges);
          const items = feedHtml(list, '').split('<div class="feed-item').slice(1);
          print(JSON.stringify({ actors: rows.map(actorOf),
            comments: h.map(c => [(c.match(/data-face="([^"]*)"/) || [])[1], c.match(/<b title="[^"]*">([^<]*)<\/b>/)[1], c.includes('class="via-token"')]),
            feed: items.map(i => [(i.match(/data-face="([^"]*)"/) || [])[1], i.match(/<span title="[^"]*">([^<]*)<\/span>/)[1], i.includes('class="via-token"')]),
            history: rows.map(a => historyLine({ field: 'status', old: 'backlog', new: 'done', actor: a }, people)),
            filter: feedActors(list, people) }));""")
        self.assertEqual(out["actors"], [
            {"key": "agents", "label": "agents via alice", "account": True, "token": "agents"},
            {"key": "agents", "label": "agents", "account": True, "token": "agents"},
            {"key": "senior-developer-a", "label": "senior-developer-a", "account": False, "token": "agents"},
            {"key": "agents", "label": "agents via x", "account": True, "token": "agents"}])  # reads like a collision: the careful way
        # the comment opens with "Maya (qa-engineer)": only the plain agent row may be credited to her, as before
        self.assertEqual(out["comments"], [["agents", "agents via alice", True], ["agents", "agents", True],
                                           ["senior-developer-a", "Jennifer", True], ["agents", "agents via x", True]])
        self.assertEqual(out["feed"], [["agents", "agents via alice", True], ["agents", "agents", True],
                                       ["senior-developer-a", "Jennifer", True], ["agents", "agents via x", True]])
        self.assertTrue(out["history"][0].startswith('agents via alice<i class="via-token"'), out["history"][0])
        self.assertTrue(out["history"][2].startswith('Jennifer<i class="via-token"'), out["history"][2])
        self.assertEqual(out["filter"], [["agents", "agents"], ["senior-developer-a", "Jennifer (senior-developer-a)"]])

    def test_the_token_mark_cannot_be_claimed(self):
        """It is drawn from `service` and `principal`, which the server sets from the principal alone."""
        mark = '<i class="via-token" title="x">'
        out = self.js(self.ACCOUNTS + f"const M = {json.dumps(mark)};" + r"""
          const rows = [by('bob', M, 'bob via ' + M), by('bob', 'agents', 'bob via agents'), by('bob', 'service', 'bob via service', false),
                        by('bob', null, 'bob'), by('local', M, M), by(null, M, M), by('local', 'agents', 'agents', true), by(null, 'agents', 'agents', true),
                        { principal: 'bob', agent: 'x', display: 'bob via x', service: 'true' }, { principal: 'bob', agent: 'x', display: 'bob via x', service: 1 }];
          const all = rows.map(a => commentsHtml({ key: 'DEMO-1', comments: [{ id: 1, author: a, body: M, created_at: '2026-11-05T10:00:00Z' }],
                                                   history: [{ id: 1, field: 'status', old: 'a', new: 'b', actor: a, created_at: '2026-11-05T10:00:00Z' }] })
                                    + feedHtml(eventChanges(ev('a.1', a, M)), ''));
          const hostile = '"><x-pwn x-pwn=1>';
          print(JSON.stringify({ all, tokens: rows.map(a => actorOf(a).token), tip: tokenMarkHtml(hostile), none: [tokenMarkHtml(''), tokenMarkHtml(null)] }));""")
        self.assertEqual(out["tokens"], [""] * 10)
        for html in out["all"]:
            seen = _Markup(html)
            self.assertNotIn(("i", "class", "via-token"), seen.attrs, html)
        seen = _Markup(out["tip"])
        self.assertEqual((seen.tags, [k for _, k, _ in seen.attrs]), (["i"], ["class", "title", "aria-label"]))
        self.assertEqual(out["none"], ["", ""])

    def test_a_board_without_accounts_is_drawn_as_before(self):
        """Byte for byte, with `display` in the answers (this server) and without it (the answers of an older one)."""
        golden = json.loads(self.GOLDEN_FILE.read_text())
        shown = "const D = true;" + self.TOKEN_FREE
        self.assertEqual(self.js(shown), golden)
        self.assertEqual(self.js("const D = false;" + self.TOKEN_FREE), golden)
        self.assertIn("Jennifer", golden["comments"], "the fixture has an agent drawn by its name")

    def test_under_accounts_the_claimed_name_gets_no_agents_face_or_name(self):
        out = self.js(self.ACCOUNTS + r"""
          const t = { key: 'DEMO-1', comments: [{ id: 1, author: spoof, body: 'Maya (qa-engineer), reporting', created_at: '2026-11-05T10:00:00Z' },
                                               { id: 2, author: by('bob', null, 'bob'), body: 'mine', created_at: '2026-11-05T10:00:00Z' },
                                               { id: 3, author: by('agents', 'web', 'agents via web'), body: 'x', created_at: '2026-11-05T10:00:00Z' }],
                      history: [{ id: 1, field: 'status', old: 'backlog', new: 'done', actor: spoof, created_at: '2026-11-05T10:00:00Z' }] };
          const h = commentsHtml(t);
          print(JSON.stringify({ faces: [...h.matchAll(/data-face="([^"]*)"/g)].map(m => m[1]), names: [...h.matchAll(/<b title="([^"]*)">([^<]*)<\/b>(<span>)?/g)].map(m => [m[1], m[2], !!m[3]]),
            history: historyLine(t.history[0], people), text: text(h),
            shown: [shownAs(actorOf(spoof), 'Maya (qa-engineer), reporting', people), shownAs(actorOf(by('local', 'senior-developer-a', 'senior-developer-a')), '', people),
                    shownAs(actorOf(by('local', 'claude', 'claude')), 'Maya (qa-engineer), reporting', people), shownAs(actorOf(by('local', 'web', 'web')), '', people)]
                   .map(s => [s.who, s.name, !!s.person, s.face]) }));""")
        # newest first: the service token claiming "web" still has a face (the token's), bob, then the spoof
        self.assertEqual(out["faces"], ["agents", "bob", "bob"])
        self.assertEqual(out["names"], [["agents via web", "agents via web", False], ["bob", "bob", False],
                                        ["bob via senior-developer-a", "bob via senior-developer-a", False]])
        self.assertNotIn("Jennifer", out["text"])
        self.assertNotIn("Dev A", out["text"])
        self.assertNotIn(">Maya<", out["text"])
        self.assertEqual(out["history"], "bob via senior-developer-a: Backlog → <b>Done</b>")
        self.assertEqual(out["shown"], [["bob", "bob via senior-developer-a", False, True],
                                        ["senior-developer-a", "Jennifer", True, True],
                                        ["qa-engineer", "Maya", True, True], ["web", "web", False, False]])

    def test_the_feed_under_accounts(self):
        out = self.js(self.ACCOUNTS + r"""
          state.me = %(member)s;
          const list = [ev('a.6', by('carol', 'web', 'carol via web'), 'six', '2026-11-12T10:05:00Z'),
                        ev('a.5', by('bob', 'claude', 'bob via claude'), 'five', '2026-11-12T10:04:00Z'),
                        ev('a.4', spoof, 'Maya (qa-engineer), four', '2026-11-12T10:03:30Z'),
                        ev('a.3', spoof, 'three', '2026-11-12T10:03:00Z'),
                        ev('a.2', by('local', 'senior-developer-a', 'senior-developer-a'), 'two', '2026-11-12T10:02:00Z'),
                        ev('a.1', by('local', 'web', 'web'), 'one', '2026-11-12T10:01:00Z')].flatMap(eventChanges);
          const h = feedHtml(list, '2026-11-12T00:00:00Z');
          const items = h.split('<div class="feed-item').slice(1);
          print(JSON.stringify({ entries: list.map(e => [e.actor, e.by, e.account]),
            own: list.map(e => isOwnActor(e.actor, e.account)),
            items: items.map(i => [i.startsWith(' unread'), (i.match(/data-face="([^"]*)"/) || [])[1] || null, i.match(/<span title="([^"]*)">([^<]*)<\/span>/).slice(1), (i.match(/class="ch"/g) || []).length]),
            actors: feedActors(list, people) }));""" % ME)
        self.assertEqual(out["entries"], [["carol", "carol via web", True], ["bob", "bob via claude", True],
                                          ["bob", "bob via senior-developer-a", True], ["bob", "bob via senior-developer-a", True],
                                          ["senior-developer-a", "senior-developer-a", False], ["web", "web", False]])
        # bob is signed in: what his tokens did is his own whatever name it claimed; carol claiming "web" is not this page
        self.assertEqual(out["own"], [False, True, True, True, False, True])
        self.assertEqual(out["items"], [
            [True, "carol", ["carol via web", "carol via web"], 1],
            [False, "bob", ["bob via claude", "bob via claude"], 1],
            [False, "bob", ["bob via senior-developer-a", "bob via senior-developer-a"], 2],  # one item, not Maya's
            [True, "senior-developer-a", ["senior-developer-a", "Jennifer"], 1],  # from before accounts: as it was
            [False, None, ["web", "web"], 1]])
        self.assertEqual(out["actors"], [["bob", "bob"], ["carol", "carol"],
                                         ["senior-developer-a", "Jennifer (senior-developer-a)"], ["web", "web"]])

    def test_an_account_named_like_an_agent_is_listed_by_its_own_name(self):
        out = self.js(self.ACCOUNTS + r"""
          const list = eventChanges(ev('a.1', by('qa-engineer', null, 'qa-engineer'), 'x'));
          print(JSON.stringify(feedActors(list, people)));""")
        self.assertEqual(out, [["qa-engineer", "qa-engineer"]])

    def test_own_changes(self):
        out = self.js(r"""
          const r = {};
          r.tokenFree = [isOwnActor('web'), isOwnActor('web', false), isOwnActor('web', true), isOwnActor('local', false)];
          state.me = %(member)s;
          r.signedIn = [isOwnActor('bob', true), isOwnActor('alice', true), isOwnActor('web', true), isOwnActor('', true),
                        isOwnActor('web', false), isOwnActor('bob', false)];
          print(JSON.stringify(r));""" % ME)
        self.assertEqual(out["tokenFree"], [True, True, False, False])
        self.assertEqual(out["signedIn"], [True, False, False, False, True, True])

    def test_a_claimed_name_cannot_add_markup_or_stand_in_front(self):
        """The name is another user's text in every sink that draws it."""
        claims = [HOSTILE, "alice via bob", "<img src=x onerror=alert(1)>", "</b><script>x-pwn</script>", "x\" onmouseover=\"x-pwn"]
        out = self.js(self.ACCOUNTS + f"const claims = {json.dumps(claims)};" + r"""
          print(JSON.stringify(claims.map(c => {
            const a = by('bob', c, 'bob via ' + c);
            const list = eventChanges(ev('a.1', a, 'body'));
            return { comments: commentsHtml({ key: 'DEMO-1', comments: [{ id: 1, author: a, body: 'x', created_at: '2026-11-05T10:00:00Z' }],
                                              history: [{ id: 1, field: 'status', old: 'a', new: 'b', actor: a, created_at: '2026-11-05T10:00:00Z' }] }),
                     history: historyLine({ field: 'status', old: 'a', new: 'b', actor: a }, people), feed: feedHtml(list, ''),
                     who: whoHtml('bob', people, 'someone', a.display), option: feedActors(list, people),
                     name: text(whoHtml('bob', people, 'someone', a.display)) };
          })));""")
        for claim, sinks in zip(claims, out):
            self.assertEqual(sinks.pop("option"), [["bob", "bob"]])
            name = html_lib.unescape(sinks.pop("name"))
            if "<" not in claim:  # (text() drops what looks like a tag from the others)
                self.assertTrue(name.endswith(f"bob via {claim}"), name)
            for name, html in sinks.items():
                with self.subTest(claim=claim, sink=name):
                    seen = _Markup(html)
                    self.assertNotIn("x-pwn", seen.tags + [a for _, a, _ in seen.attrs], html)
                    self.assertFalse({"script", "img"} & set(seen.tags), html)
                    self.assertEqual([a for a in seen.attrs if a[1].startswith("on")], [], html)
                    self.assertIn("bob via ", html_lib.unescape(html))
                    if name != "history":  # the face is the principal's
                        self.assertEqual({v for _, k, v in seen.attrs if k == "data-face"}, {"bob"}, html)


class AutoUpdateTests(UiLogicTestCase):
    """Auto-update (the build stamp), the health banner and the version label: api.js (TKT-132)."""
    MODULES = ("api",)
    PAGE = r"""
      let reloads = 0; location.reload = () => { reloads++; };
      // a page with no dialog, picker or focused field open: quiet unless a card is being dragged
      document = { activeElement: null, querySelector: s => s === '#picker' ? { hidden: true } : s === '#updateNote' ? {} : null };
      let clock = 0; Date.now = () => clock;
      let served = 'v2', metaCalls = 0, down = false;
      fetch = async (url, init) => { metaCalls++; if (down) throw new TypeError('offline');
                                     return { ok: true, json: async () => ({ build: served }) }; };
      const settle = async () => { for (let i = 0; i < 20; i++) await null; };   // let the /meta re-check finish
    """

    def test_reloads_only_when_version_changes_and_moment_is_quiet(self):
        out = self.js(self.PAGE + r"""
          (async () => {
            const log = [];
            noteVersion('v1'); noteVersion('v1'); noteVersion(undefined); log.push(reloads, metaCalls);  // first stamp is just remembered
            state.dragging = true;
            noteVersion('v2'); log.push(reloads, state.updatePending, metaCalls);                     // mid-drag: wait, show note
            state.dragging = false; clock = 5000;
            log.push(maybeUpdate()); await settle(); log.push(reloads, metaCalls);                      // quiet, settled: reload
            return log;
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out, [0, 0, 0, True, 0, True, 1, 1])

    def test_never_reloads_in_the_middle_of_a_deploy(self):
        """TKT-132: a git pull changes files one by one and the stamp with them. The page asks /meta again before it
        reloads, and reloads only once the stamp has held for UPDATE_SETTLE_MS."""
        out = self.js(self.PAGE + r"""
          (async () => {
            const log = [];
            noteVersion('v1');
            clock = 1000; noteVersion('v2'); await settle();              // first sight of v2: too fresh to trust
            log.push(['fresh', reloads, metaCalls]);
            served = 'v3'; clock = 6000; maybeUpdate(); await settle();   // the pull is still going: wait again
            log.push(['moving', reloads, state.updateBuild]);
            clock = 8000; maybeUpdate(); await settle();                  // v3 for 2 s only
            log.push(['young', reloads]);
            down = true; clock = 20000; maybeUpdate(); await settle();    // server restarting: no reload, no error
            log.push(['down', reloads, state.updateChecking]);
            down = false; maybeUpdate(); await settle();                  // v3 has held: reload
            log.push(['settled', reloads, UPDATE_SETTLE_MS]);
            return log;
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out, [["fresh", 0, 1], ["moving", 0, "v3"], ["young", 0], ["down", 0, False],
                               ["settled", 1, 3000]])

    def test_an_undone_change_needs_no_reload(self):
        out = self.js(self.PAGE + r"""
          (async () => {
            noteVersion('v1'); noteVersion('v2'); served = 'v1'; clock = 9000; maybeUpdate(); await settle();
            return [reloads, state.updatePending, maybeUpdate()];
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out, [0, False, False])

    def test_load_meta(self):
        out = self.js(self.PAGE + r"""
          fetch = async (url, init) => ({ ok: true, json: async () => ({ build: 'b1', server_version: '0.3.0', ui: { photos: ['ann'] }, url, init }) });
          loadMeta().then(m => print(JSON.stringify({ url: m.url, init: m.init, photos: [...state.PHOTOS],
                                                      app: state.APP_VERSION, same: m === state.META })));""")
        self.assertEqual(out, {"url": "/api/v1/meta", "init": {"method": "GET", "headers": {"Content-Type": "application/json"}},
                               "photos": ["ann"], "app": "b1", "same": True})

    def test_load_meta_again_after_sign_in_fills_and_clears_the_portraits(self):
        """TKT-327: without credentials the server lists no portraits. Whatever /meta says last is what the page
        shows: a face with a portrait after sign-in, the drawn face again when the list is empty."""
        out = self.js(r"""
          let answer = { build: 'b1', ui: { photos: [], status_labels: {} } };
          fetch = async () => ({ ok: true, json: async () => answer });
          const shows = () => [[...state.PHOTOS], photoOf('Ann')];
          (async () => {
            const log = [];
            await loadMeta(); log.push(shows());
            answer = { build: 'b1', ui: { photos: ['ann'], status_labels: { backlog: 'Backlog' } } };
            await loadMeta(); log.push(shows());
            answer = { build: 'b1', ui: { photos: [], status_labels: {} } };
            await loadMeta(); log.push(shows());
            answer = { build: 'b1' };
            await loadMeta(); log.push(shows());
            return log;
          })().then(r => print(JSON.stringify(r)));""", modules=("api", "people"))
        self.assertEqual(out, [[[], None], [["ann"], "ann"], [[], None], [[], None]])

    def test_the_page_asks_who_it_is_before_it_asks_for_meta(self):
        """TKT-327: main.js loads /meta only once the session is known (startSession: a 401 leaves for the login
        page, and signing in loads the board page anew), so the /meta it keeps is never the one for a caller
        without credentials. The login page never asks for /meta or a portrait."""
        main = MAIN.read_text()
        start = main.index("if (!await startSession()) return;")
        self.assertEqual(main.count("await loadMeta()"), 1)
        self.assertLess(start, main.index("await loadMeta()"))
        self.assertNotIn("loadMeta", main[:start].split("(async () => {")[-1])
        for name in ("login.js",):
            text = (JS_DIR / name).read_text()
            self.assertNotIn("/meta", text)
            self.assertNotIn("faces", text)
        self.assertNotIn("faces/", (ROOT / "static" / "login.html").read_text())

    def test_version_text(self):
        """TKT-67: the release version under the sidebar, the build stamp in its tooltip."""
        out = self.js(r"""print(JSON.stringify([versionText({ server_version: '0.1.0', build: 'abc123' }),
                                                    versionText({ build: 'abc123' }), versionText(null)]));""")
        self.assertEqual(out, [{"text": "v0.1.0", "title": "Lesto 0.1.0 · build abc123"}, None, None])

    def test_unreachable_banner_says_lesto(self):
        """TKT-141: the banner shown when the server is gone uses the visible product name."""
        out = self.js(r"""print(JSON.stringify(healthBanner(null)));""")
        self.assertIn("Lesto server is not reachable", out)

    def test_setup_warnings_show_in_the_banner_escaped(self):
        """TKT-296: health's `warnings` (a public URL without https, ...) are banner lines of their own."""
        out = self.js(r"""print(JSON.stringify([
            healthBanner({ warnings: ['LESTO_PUBLIC_URL <b>is not https</b>'], backups: { warnings: [] } }),
            healthBanner({ backups: { warnings: [] } }), healthBanner({ warnings: [], backups: { warnings: [] } })]));""")
        self.assertEqual(out[0], "<div><b>⚠ Setup:</b> LESTO_PUBLIC_URL &lt;b&gt;is not https&lt;/b&gt;</div>")
        self.assertEqual(out[1:], ["", ""])

    def test_database_banner_lines(self):
        """TKT-122 (ADR-0010 §6): health's database state shows in the banner, one plain line per problem."""
        out = self.js(r"""
          const cur = { type: 'postgresql', schema: 'current', reachable: true, lease: 'held', warnings: [] };
          print(JSON.stringify({
            ok: databaseWarnings(cur), sqlite: databaseWarnings({ type: 'sqlite', schema: 'current' }), none: databaseWarnings(undefined),
            connecting: databaseWarnings({ ...cur, reachable: false, starting: true, schema: 'unknown' }),
            down: databaseWarnings({ ...cur, reachable: false, since: '2026-11-11T08:05:09Z', reason: 'unreachable', starting: true }),
            auth: databaseWarnings({ ...cur, reachable: false, since: '2026-11-11T08:05:09Z', reason: 'authentication failed' }),
            busy: databaseWarnings({ ...cur, reachable: false, pool_exhausted: true }),
            migrating: databaseWarnings({ ...cur, starting: true, schema: 'unknown', schema_reason: 'not checked yet' }),
            pending: databaseWarnings({ ...cur, schema: 'pending' }), newer: databaseWarnings({ ...cur, schema: 'newer' }),
            blocked: databaseWarnings({ ...cur, schema: 'blocked', schema_reason: 'run CREATE EXTENSION pg_trgm;' }),
            lost: databaseWarnings({ ...cur, lease: 'lost', warnings: ['PostgreSQL fsync=off: x'] }),
            html: healthBanner({ backups: { warnings: [] }, database: { ...cur, schema: 'blocked', schema_reason: '<b>' } }),
          }));""")
        self.assertEqual((out["ok"], out["sqlite"], out["none"]), ([], [], []))
        self.assertEqual(out["connecting"], ["Lesto is starting and connecting to its database."])
        self.assertEqual(len(out["down"]), 1)
        self.assertIn("cannot reach its database since 08:05 UTC", out["down"][0])
        self.assertIn("authentication failed", out["auth"][0])
        self.assertIn("connection is busy", out["busy"][0])
        self.assertEqual(len(out["migrating"]), 1)
        self.assertIn("starting", out["migrating"][0])
        self.assertIn("lesto db upgrade", out["pending"][0])
        self.assertIn("newer Lesto", out["newer"][0])
        self.assertIn("(run CREATE EXTENSION pg_trgm;)", out["blocked"][0])
        self.assertEqual(len(out["lost"]), 2)
        self.assertIn("lost its database lease", out["lost"][0])
        self.assertEqual(out["lost"][1], "PostgreSQL fsync=off: x")
        self.assertIn("<b>⚠ Database:</b>", out["html"])
        self.assertIn("&lt;b&gt;", out["html"], "the reason is escaped")


class BrandTests(unittest.TestCase):
    """TKT-141: people see Lesto (name, logo, icons). TKT-99 renamed the internal identifiers too."""
    STATIC = ROOT / "static"

    def test_no_visible_baton_in_page(self):
        names = ["index.html", "app.css", "boot.js", *(f"js/{p.name}" for p in sorted(JS_DIR.glob("*.js")))]  # TKT-129, TKT-133
        html = "".join((self.STATIC / name).read_text() for name in names)
        # Any "Baton" here would be on screen (the localStorage fallback uses lowercase 'baton.').
        leftovers = [line for line in html.splitlines() if re.search(r"\bBaton\b", line)]
        self.assertEqual(leftovers, [])
        for visible in ("<title>Lesto</title>", 'apple-mobile-web-app-title" content="Lesto"',
                        '<span class="brand">Lesto</span>', "Lesto has been updated."):
            self.assertIn(visible, html)
        self.assertNotIn("localStorage.getItem('baton.", html)  # TKT-99: only prefGet reads old keys

    def test_manifest_and_icons(self):
        m = json.loads((self.STATIC / "manifest.webmanifest").read_text())
        self.assertEqual((m["name"], m["short_name"]), ("Lesto", "Lesto"))
        for name, size in (("apple-touch-icon.png", 180), ("icon-192.png", 192), ("icon-512.png", 512)):
            with self.subTest(icon=name):
                head = (self.STATIC / name).read_bytes()[:24]
                self.assertEqual(head[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(struct.unpack(">II", head[16:24]), (size, size))
        for svg in ("favicon.svg", "logo.svg"):
            with self.subTest(svg=svg):
                text = (self.STATIC / svg).read_text()
                self.assertIn('aria-label="Lesto"', text)
                self.assertIn("#ffb224", text)  # the Pocket's amber dot


class AgeTests(UiLogicTestCase):
    """TKT-25: time in status on active cards (cards.js, fmtAge in util.js)."""
    MODULES = ("util", "cards")

    def test_age(self):
        out = self.js(r"""
          const now = Date.parse('2026-11-10T12:00:00Z'), D = 86400000;
          const t = (status, ago) => ({ description: '', ...T('x', [], { status, status_since: new Date(now - ago).toISOString() }) });
          const cases = [t('in_review', 30 * 60000), t('in_review', 5 * 3600000), t('in_test', 3.5 * D), t('in_progress', 7 * D), t('backlog', 9 * D)];
          print(JSON.stringify({
            fmt: cases.map(c => { const ms = ageMs(c, now); return ms === null ? null : fmtAge(ms); }),
            lvl: cases.map(c => ageLevel(c, now)),
          }));""")
        self.assertEqual(out["fmt"], ["30m", "5h", "3d", "7d", None])  # backlog cards never show an age
        self.assertEqual(out["lvl"], ["", "", "warn", "bad", ""])  # default threshold 3 days, red after 6


class StatusTests(UiLogicTestCase):
    """TKT-35: the status helpers (util.js) follow the open project's workflow."""
    MODULES = ("util",)
    BOARD = """state.boardData = { columns: [], project: { statuses: [
      { id: 'idea', label: 'Idea', kind: 'waiting', color: '#010203' }, { id: 'build', label: 'Build', kind: 'active', color: '#040506' },
      { id: 'closed', label: 'Closed', kind: 'finished', color: '#070809' }] } };"""

    def test_status_helpers_follow_the_open_projects_workflow(self):
        out = self.js(self.BOARD + """print(JSON.stringify([firstStatus(), isActive('build'), isActive('in_review'), isFinished('closed'),
          isFinished('done'), statusColor('build'), statusColor('gone'), statusLabel('closed')]));""")
        self.assertEqual(out, ["idea", True, False, True, False, "#040506", "#6f6d68", "Closed"])

    def test_without_a_board_it_is_the_default_workflow(self):
        out = self.js("state.boardData = null; print(JSON.stringify([firstStatus(), isActive('in_test'), isFinished('done'), isFinished('backlog')]));")
        self.assertEqual(out, ["backlog", True, True, False])

    def test_feed_labels_come_from_other_workflows_too(self):
        out = self.js(self.BOARD + "state.META.ui.status_labels = { packed: 'Packed' }; print(JSON.stringify([statusLabel('packed'), statusLabel('gone')]));")
        self.assertEqual(out, ["Packed", "gone"])


class CountTextTests(UiLogicTestCase):
    """TKT-272: a count of one reads "1 ticket", wherever the page writes a count."""
    MODULES = ("util", "board")

    def test_only_one_takes_the_singular(self):
        out = self.js("print(JSON.stringify([0, 1, 2, 11, 21].map(n => plural(n, 'ticket')).concat(plural(1, 'person', 'people'), plural(2, 'person', 'people'))));")
        self.assertEqual(out, ["0 tickets", "1 ticket", "2 tickets", "11 tickets", "21 tickets", "1 person", "2 people"])

    def test_board_header_counts_one_ticket_on_phone_and_desktop(self):
        # CSS shows the eyebrow's .tc on phones and the title's .tcount on wider screens: the same words in both
        out = self.js("""print(JSON.stringify([0, 1, 2].map(total => {
          const html = titleHtml({ key: 'DEMO', name: 'Demo', description: '', total }, false);
          return [html.match(/<span class="tc">· ([^<]*)</)[1], html.match(/<i class="tcount">([^<]*)</)[1]]; })));""")
        self.assertEqual(out, [["0 tickets", "0 tickets"], ["1 ticket", "1 ticket"], ["2 tickets", "2 tickets"]])

    def test_sidebar_tooltip_counts_one_ticket(self):
        out = self.js("""print(JSON.stringify([1, 4].map(total =>
          projectButtonsHtml([{ key: 'DEMO', name: 'Demo', total, archived: false }], null).match(/title="([^"]*)"/)[1])));""")
        self.assertEqual(out, ["Demo · 1 ticket", "Demo · 4 tickets"])

    def test_no_page_script_writes_a_bare_plural_after_a_number(self):
        """A template that puts a number straight before a fixed plural noun reads "1 tickets" at one."""
        nouns = "tickets|labels|comments|changes|projects|releases|epics|people|agents|columns"
        bare = re.compile(r"\$\{[\w.]+\} (?:new )?(?:%s)\b" % nouns)
        hits = [f"{f.name}:{i}: {m.group(0)}" for f in sorted((ROOT / "static" / "js").glob("*.js"))
                for i, line in enumerate(f.read_text().splitlines(), 1) for m in bare.finditer(line)
                if not line.lstrip().startswith(("//", "*", "/**"))]
        self.assertEqual(hits, [])


class WorkflowUiTests(UiLogicTestCase):
    """TKT-35: the workflow dialogs' pieces (workflows.js)."""
    MODULES = ("workflows",)

    def test_stranded_statuses_only_with_tickets_and_no_match(self):
        out = self.js("""print(JSON.stringify(strandedStatuses({ a: 2, b: 0, c: 1 },
          [{ id: 'a', label: 'A' }, { id: 'b', label: 'B' }, { id: 'c', label: 'C' }], [{ id: 'c', label: 'C' }])));""")
        self.assertEqual(out, [{"id": "a", "label": "A", "count": 2}])

    def test_map_rows_escape_labels_and_keep_choices(self):
        out = self.js("""const h = wfMapHtml([{ id: 'a', label: '<b>', count: 1 }], [{ id: 'x', label: 'To Do' }], { a: 'To Do' });
          print(JSON.stringify([h.includes('<b>'), h.includes('selected'), wfMapHtml([], [])]));""")
        self.assertEqual(out, [False, True, ""])

    def test_chips_escape_labels(self):
        self.assertFalse(self.js("print(JSON.stringify(wfChips([{ label: '<img>', color: '#000000' }]).includes('<img>')));"))


class MarkdownTests(UiLogicTestCase):
    MODULES = ("markdown",)

    def test_md_escapes_and_links_known_keys(self):
        out = self.js(r"""print(JSON.stringify([md('**hi** <script>x</script> see DEMO-21 and LL-061'), md('`a<b`')]));""")
        self.assertIn("<strong>hi</strong>", out[0])
        self.assertNotIn("<script>", out[0])
        self.assertIn('data-open="DEMO-21"', out[0])
        self.assertNotIn('data-open="LL-061"', out[0])  # leading zero: an external ID, not a Baton key
        self.assertEqual(out[1], "<p><code>a&lt;b</code></p>")

    def test_task_lists(self):
        """TKT-168: "- [ ]" / "- [x]" items are read-only checkboxes; plain items and look-alikes stay as they were."""
        out = self.js(r"""print(JSON.stringify([
          md('- [ ] todo\n- [x] done\n- [X] also done\n- plain'),
          md('1. [ ] first\n2. [x] second'),
          md('- [ ]'),
          md('- [x](https://example.com) a link, not a task\n- [y] not a task\n- [ ]no space'),
          md('[ ] outside a list'),
          md('- [ ] **bold** `code` DEMO-21'),
        ]));""")
        self.assertEqual(out[0], '<ul><li class="task"><input type="checkbox" disabled> todo</li>'
                                 '<li class="task"><input type="checkbox" disabled checked> done</li>'
                                 '<li class="task"><input type="checkbox" disabled checked> also done</li>'
                                 '<li>plain</li></ul>')
        self.assertEqual(out[1], '<ol><li class="task"><input type="checkbox" disabled> first</li>'
                                 '<li class="task"><input type="checkbox" disabled checked> second</li></ol>')
        self.assertEqual(out[2], '<ul><li class="task"><input type="checkbox" disabled> </li></ul>')
        self.assertNotIn("checkbox", out[3])
        self.assertIn('<a href="https://example.com"', out[3])
        self.assertEqual(out[4], "<p>[ ] outside a list</p>")
        self.assertIn('disabled> <strong>bold</strong> <code>code</code> <a href="#" data-open="DEMO-21">', out[5])

    def test_strikethrough(self):
        """TKT-169: ~~text~~ is <del>; code spans and links are left alone; spaces just inside the ~~ don't count."""
        out = self.js(r"""print(JSON.stringify([
          md('~~old text~~ new'), md('a ~~b~~ and ~~c~~'), md('~~x~~'), md('~~a~b~~'), md('**~~both~~**'),
          md('~~ spaced ~~'), md('~~not closed'), md('`~~code~~`'), md('https://ex.com/a~~b~~c'),
          md('- [x] ~~dropped~~'), md('# ~~title~~'),
        ]));""")
        self.assertEqual(out[0], "<p><del>old text</del> new</p>")
        self.assertEqual(out[1], "<p>a <del>b</del> and <del>c</del></p>")
        self.assertEqual(out[2], "<p><del>x</del></p>")
        self.assertEqual(out[3], "<p><del>a~b</del></p>")
        self.assertEqual(out[4], "<p><strong><del>both</del></strong></p>")
        self.assertEqual(out[5], "<p>~~ spaced ~~</p>")
        self.assertEqual(out[6], "<p>~~not closed</p>")
        self.assertEqual(out[7], "<p><code>~~code~~</code></p>")
        self.assertIn('href="https://ex.com/a~~b~~c"', out[8])
        self.assertNotIn("<del>", out[8])
        self.assertIn("checked> <del>dropped</del></li>", out[9])
        self.assertEqual(out[10], "<h4><del>title</del></h4>")

    def test_strikethrough_pairs_like_gfm(self):
        """TKT-170 (Ruth's cases): an unclosed ~~ no longer pairs with a later ~~ inside bold, runs of three or more
        tildes stay literal, and a ~~ only opens or closes where GFM's flanking rules allow."""
        out = self.js(r"""print(JSON.stringify([
          md('~~a and **~~b~~**'),
          md('Strike: ~~unclosed and `~~code~~` and **~~bold strike~~**'),
          md('~~~triple~~~'), md('~~~~'), md('~~'), md('a~~b'), md('~~a~~~'),
          md('~~**strike bold**~~'), md('x~~y~~z'), md('(~~a~~)'), md('~~a ~~b~~ c~~'),
          md('~~a~~ and ~~b'), md('**~~a** b~~'),
        ]));""")
        self.assertEqual(out[0], "<p>~~a and <strong><del>b</del></strong></p>")
        self.assertEqual(out[1], "<p>Strike: ~~unclosed and <code>~~code~~</code> and <strong><del>bold strike</del></strong></p>")
        self.assertEqual(out[2:7], ["<p>~~~triple~~~</p>", "<p>~~~~</p>", "<p>~~</p>", "<p>a~~b</p>", "<p>~~a~~~</p>"])
        self.assertEqual(out[7], "<p><del><strong>strike bold</strong></del></p>")
        self.assertEqual(out[8], "<p>x<del>y</del>z</p>")              # inside a word, as on GitHub
        self.assertEqual(out[9], "<p>(<del>a</del>)</p>")
        self.assertEqual(out[10], "<p><del>a <del>b</del> c</del></p>")  # nested pairs
        self.assertEqual(out[11], "<p><del>a</del> and ~~b</p>")
        self.assertEqual(out[12], "<p>**<del>a** b</del></p>")  # crossing: the strike wins, bold stays literal
        for html in out:  # whatever pairs, the tags stay balanced
            self.assertEqual(html.count("<del>"), html.count("</del>"))
            self.assertEqual(html.count("<strong>"), html.count("</strong>"))
            self.assertIsNone(re.search(r"<strong>[^<]*</del>|<del>[^<]*</strong>", html), html)

    def test_strikethrough_stays_escaped(self):
        """TKT-169: <del> is the only markup ~~ adds; what is inside is escaped as before."""
        out = self.js(r"""print(JSON.stringify([
          md('~~<script>alert(1)</script>~~'), md('~~a</del><img src=x onerror=alert(1)>~~'),
          md('~~" onmouseover="alert(1)~~'),
        ]));""")
        self.assertEqual(out[0], "<p><del>&lt;script&gt;alert(1)&lt;/script&gt;</del></p>")
        self.assertEqual(out[1], "<p><del>a&lt;/del&gt;&lt;img src=x onerror=alert(1)&gt;</del></p>")
        self.assertEqual(out[2], "<p><del>&quot; onmouseover=&quot;alert(1)</del></p>")
        for html in out:
            self.assertEqual(re.findall(r"<(?!/?(?:p|del)>)", html), [])

    def test_task_lists_stay_escaped(self):
        """TKT-168: the checkbox is the only markup a task item adds; its text is escaped like any other."""
        out = self.js(r"""print(JSON.stringify([
          md('- [ ] <img src=x onerror=alert(1)>'),
          md('- [x] "><input checked onfocus=alert(1)> `<b>`'),
          md('- [<script>] x\n- [ ] </li><script>alert(1)</script>'),
        ]));""")
        self.assertEqual(out[0], '<ul><li class="task"><input type="checkbox" disabled> &lt;img src=x onerror=alert(1)&gt;</li></ul>')
        self.assertEqual(out[1], '<ul><li class="task"><input type="checkbox" disabled checked> '
                                 '&quot;&gt;&lt;input checked onfocus=alert(1)&gt; <code>&lt;b&gt;</code></li></ul>')
        for html in out:
            self.assertNotIn("<script", html)
            self.assertNotIn("<img", html)
            self.assertEqual(html.count("<input"), html.count('<input type="checkbox" disabled'))
        self.assertIn("&lt;/li&gt;&lt;script&gt;", out[2])


HOSTILE = """\"'></select></a></div><x-pwn x-pwn=1>"""


class _Markup(HTMLParser):
    """The tags and attributes a browser's tokenizer would see in a piece of markup."""

    def __init__(self, html):
        super().__init__()
        self.tags, self.attrs = [], []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [(tag, k, v) for k, v in attrs]


class HostileTextTests(UiLogicTestCase):
    """TKT-247: ticket text, names, labels and workflow names are written by other users. None of them may add
    markup, and none may stop the page drawing."""
    MODULES = ("markdown", "cards", "board", "ticket-dialog", "workflows", "feed", "faces", "people", "filters",
               "dragdrop", "onboarding", "session", "api")

    def test_no_sink_lets_text_add_markup(self):
        out = self.js(f"const H = {json.dumps(HOSTILE)};" + r"""
          const st = [{ id: 'a', label: H, color: '#123456', kind: 'active' }, { id: 'b', label: 'B', color: '#123456', kind: 'ready' }];
          const t = T(H, [H, H + '2', H + '3', H + '4'], { status: 'a', status_since: '2026-01-01T00:00:00Z', assignee: H,
            parent: 'DEMO-9', blocked: true, blocked_by: [H], release: H, comment_count: 1, position: 1,
            description: H, children: [], created_at: '2026-01-01T00:00:00Z' });
          state.boardData = { project: { key: 'DEMO', name: H, statuses: st, people: {} }, columns: [{ status: 'a', tickets: [t] }],
                              releases: [{ name: H, created_at: '2026-01-01T00:00:00Z' }] };
          state.epicIndex = new Map([['DEMO-9', { key: 'DEMO-9', title: H, status: 'a', done: 0, total: 1, active: 1 }]]);
          const agent = { name: H, alias: H, look: H };
          state.PEOPLE = { [H]: agent }; state.projects = [{ key: 'DEMO', people: state.PEOPLE }];
          const who = { principal: H, agent: H }, when = '2026-01-01T00:00:00Z';
          const fields = ['created', 'status', 'release', 'comment', 'title', 'labels', 'blocked_by', 'parent', 'assignee', H];
          const project = { key: 'DEMO', name: H, description: H, path: H, total: 1, archived: false, statuses: st, workflow: { id: 1, name: H } };
          print(JSON.stringify({
            card: cardHtml(t), mate: mateHtml(H), projects: projectButtonsHtml([project], 'DEMO'), epics: epicsHtml(),
            released: releasedHtml([t]), empty: emptyHtml([project], true), banner: archivedBannerHtml(project),
            progress: progressHtml(st, { a: 1, b: 1 }),
            comments: commentsHtml({ key: 'DEMO-1', comments: [{ author: who, body: H, created_at: when }],
              history: [{ field: H, old: H, new: H, actor: who, created_at: when }] }),
            describe: fields.map(field => describe({ ticket: 'DEMO-1', field, old: field === 'labels' ? '[]' : H,
              new: field === 'labels' ? JSON.stringify([H]) : H })).join(''),
            assignee: assigneeField(H, 'DEMO-1'), freeAssignee: assigneeField(H, 'DEMO-1', true),
            children: childrenHtml([H]), childrenOnBoard: childrenHtml([t.key]),
            status: options(['a', H], 'a', { a: H, [H]: H }),
            chips: wfChips(st), map: wfMapHtml([{ id: H, label: H, count: 1 }], st),
            workflow: workflowFieldHtml([{ id: 1, name: H, visibility: 'all' }], 1),
            del: deleteWarningHtml(project), face: avatarHtml(H, 34), who: whoHtml(H, state.PEOPLE, H),
            faceCard: faceCardHtml(H),
            guide: guideHtml({ steps: guideSteps({ projects: 1, tickets: [], copied: false }), place: 'board', project,
              mcp: { known: false, remote: true, cmds: [{ kind: 'package', line: H }, { kind: 'checkout', line: H }] }, snippet: H, agentTicket: { key: H, created_by: who } }),
            menu: userMenuHtml({ user: { username: H, display_name: H, role: H } }),
            health: healthBanner({ warnings: [H], database: { warnings: [H] }, backups: { warnings: [H] } }),
          }));""")
        for name, html in out.items():
            with self.subTest(sink=name):
                seen = _Markup(html)
                self.assertNotIn("x-pwn", seen.tags + [a for _, a, _ in seen.attrs], html)
                self.assertEqual([a for a in seen.attrs if a[1].startswith("on") or (a[1] in ("href", "src") and
                                  "x-pwn" in (a[2] or ""))], [], html)

    def test_status_labels_stay_text(self):
        """The two sinks TKT-247 found: the progress bar's tooltip and the ticket dialog's status list."""
        out = self.js(r"""
          const l = '"><a href=//evil.example>x', st = [{ id: 'a', label: l, color: '#123456' }, { id: 'constructor', label: 'C', color: '#123456' }];
          print(JSON.stringify([progressHtml(st, { a: 2 }), options(['a'], 'a', { a: '</select><b>' })]));""")
        self.assertEqual(_Markup(out[0]).tags, ["div"])  # one segment: the status without tickets has none
        self.assertEqual(_Markup(out[1]).tags, ["option"])
        self.assertIn("&lt;/select&gt;&lt;b&gt;", out[1])

    def test_names_of_object_members_are_just_names(self):
        """An assignee, author or label called "__proto__", "constructor" or "toString" blanked the whole board."""
        out = self.js(r"""
          const names = ['__proto__', 'constructor', 'toString', 'hasOwnProperty'];
          state.PEOPLE = {}; state.PEOPLE_ANY = {}; state.projects = [{ key: 'DEMO', people: {} }];
          const r = names.map(n => {
            state.avatarIndex = buildAvatars([n]);
            const t = T('x', [n], { assignee: n, status: 'in_progress' });
            return [personOf(n).display === Object.prototype[n]?.name, speaker(n, '', {}), cardHtml(t).includes('undefined'),
              describe({ ticket: 'DEMO-1', field: 'assignee', new: n }), actorLabel(n, {}), whoHtml(n, {}, '').includes('>' + n + '<'),
              assigneeText(t), mateHtml(n).includes('undefined')];
          });
          const counts = countLabels([T('a', names), T('b', ['constructor'])]);
          const groups = spellings(names.map(label => ({ label, count: 1 })).concat({ label: 'Constructor', count: 1 }));
          print(JSON.stringify({ r, counts: Object.entries(counts).sort(), groups: groups.map(g => g.map(l => l.label)) }));""")
        for name, row in zip(["__proto__", "constructor", "toString", "hasOwnProperty"], out["r"]):
            with self.subTest(name=name):
                self.assertEqual(row[1], name)
                self.assertFalse(row[2])
                self.assertIn(f">{name}</b>", row[3])
                self.assertEqual(row[4], name)
                self.assertTrue(row[5])
                self.assertEqual(row[6], name.lower() + " ")
                self.assertFalse(row[7])
        self.assertEqual(dict(out["counts"]), {"__proto__": 1, "constructor": 2, "hasOwnProperty": 1, "toString": 1})
        self.assertEqual(out["groups"], [["constructor", "Constructor"]])

    def test_markdown_only_ever_makes_its_own_markup(self):
        payloads = [
            "<img src=x onerror=alert(1)>", "<svg/onload=alert(1)>", "</p><script>alert(1)</script>",
            "[x](javascript:alert(1))", "[x](JaVaScRiPt:alert(1))", "[x](data:text/html,<script>)", "[x](vbscript:a)",
            "[x](//evil.example)", "[x](http://a\"onmouseover=\"alert(1))", "http://a'onfocus='alert(1)",
            "![i](http://a/x.png\"onerror=\"alert(1))", "&#60;script&#62;", "&lt;script&gt;",
            "```\"><script>\nalert(1)\n```", "`<b>` **<i>** *<u>* _<s>_ ~~<q>~~", "# <h1 onclick=a>", "> <iframe>",
            "- <li onclick=a>", "1. [x] <input autofocus>", "[`c`](http://a.example)", "[x](http://a/`b`)",
            "http://a/`\"`", "\x000\x01", "`a` \x000\x01 \x009\x01", "[\x000\x01](http://a.example) `c`",
            "[x](http://a/\x000\x01) `c`", "DEMO-1\" onmouseover=\"a", "[DEMO-1](http://a.example) http://b/DEMO-1",
        ]
        out = self.js(f"print(JSON.stringify({json.dumps(payloads)}.map(p => md(p))));", ("markdown",))
        allowed = {"p", "br", "strong", "em", "del", "code", "pre", "a", "ul", "ol", "li", "input", "blockquote", "h4", "h5", "h6"}
        for payload, html in zip(payloads, out):
            with self.subTest(payload=payload):
                seen = _Markup(html)
                self.assertLessEqual(set(seen.tags), allowed, html)
                for tag, attr, value in seen.attrs:
                    self.assertIn((tag, attr), {("a", "href"), ("a", "target"), ("a", "rel"), ("a", "data-open"),
                                                ("li", "class"), ("input", "type"), ("input", "disabled"), ("input", "checked")}, html)
                    if attr == "href":
                        self.assertRegex(value, r"^(#$|https?://)", html)
                        self.assertNotRegex(value, r"[\x00-\x1f]", html)
                self.assertNotRegex(html, r"[\x00\x01]|undefined")

    def test_markdown_placeholders_cannot_be_typed(self):
        """md() marks stashed code and links with U+0000 n U+0001; typed ones repeated or broke the page's text."""
        out = self.js(r"""print(JSON.stringify([md('`a` \u00000\u0001 \u00007\u0001'), md('[see `x`](http://a.example)')]));""",
                      ("markdown",))
        self.assertEqual(out[0], "<p><code>a</code> 0 7</p>")
        self.assertEqual(out[1], '<p><a href="http://a.example" target="_blank" rel="noopener">see <code>x</code></a></p>')

    def test_a_drop_from_outside_the_board_sends_nothing(self):
        """A drag from another page carries its own text; it must not become a path of an API write."""
        out = self.js(r"""
          state.boardData = { project: { key: 'DEMO' }, columns: [{ status: 'backlog', tickets: [] }] };
          const sent = [];
          fetch = async (url, o) => { sent.push(o.method + ' ' + url); return { ok: true, status: 200, json: async () => ({}) }; };
          const zone = { dataset: { status: 'done' }, querySelectorAll: () => [] };
          (async () => {
            await moveToStatus('../projects/DEMO', 'done');
            await dropCard('../projects/DEMO', zone, 0);
            print(JSON.stringify(sent.filter(s => !s.startsWith('GET '))));
          })();""", ("dragdrop", "board", "api"))
        self.assertEqual(out, [])


class ActivityTextTests(UiLogicTestCase):
    """TKT-24: feed entries read as sentences (feed.js)."""
    MODULES = ("feed",)

    def test_describe(self):
        out = self.js(r"""
          const strip = h => h.replace(/<[^>]+>/g, '');
          print(JSON.stringify([
            { field: 'status', old: 'in_test', new: 'done' }, { field: 'created', new: 'backlog' },
            { field: 'labels', old: '["a","b"]', new: '["b","c"]' }, { field: 'blocked_by', old: 'X-1', new: '(none)' },
            { field: 'release', new: 'v0.2' }, { field: 'assignee', old: 'a', new: '' }, { field: 'weird', old: '1', new: '2' },
          ].map(e => strip(describe(e)))));""")
        self.assertEqual(out, ["In Test → Done", "Created in Backlog", "Labels +c a", "No longer blocked",
                               "Release v0.2", "Unassigned", "weird: 1 → 2"])

    def test_assignment_uses_agent_name(self):
        out = self.js(r"""
          state.projects = [{ key: 'LL', people: { 'qa-engineer': { name: 'Priya' } } }];
          print(JSON.stringify([describe({ ticket: 'LL-1', field: 'assignee', new: 'qa-engineer' }),
                                describe({ ticket: 'LL-1', field: 'assignee', new: 'sre-engineer' })]));""")
        self.assertIn(">Priya</b>", out[0])
        self.assertIn(">sre-engineer</b>", out[1])  # no agent file entry: the role name stays


class FeedEventTests(UiLogicTestCase):
    """TKT-106: the feed reads /api/v1/events. Each ticket event becomes the entries the legacy /activity gave (one
    per field), and the unread count stops at the 'seen' time (feed.js)."""
    MODULES = ("feed",)
    EVENTS = r"""
      const who = agent => ({ principal: 'local', agent });
      const sum = { key: 'DEMO-4', title: 'Then', status: 'done', type: 'bug', priority: 'high', assignee: null };
      const ev = (id, type, data, at = '2026-11-12T10:00:00Z', agent = 'senior-developer-a', key = 'DEMO-4') =>
        ({ id, type, occurred_at: at, project: 'DEMO', subject: { type: 'ticket', key }, actor: who(agent), request_id: 'r', data });
    """

    def test_events_read_like_the_history(self):
        out = self.js(self.EVENTS + r"""
          const strip = h => h.replace(/<[^>]+>/g, '').trim();
          const all = [
            ev('a.1', 'ticket.created', { ticket: { ...sum, status: 'backlog' } }),
            ev('a.2', 'ticket.moved', { ticket: sum, from: 'in_test', to: 'done' }),
            ev('a.3', 'ticket.moved', { ticket: sum, from: 'done', to: 'released', release: 'v0.3' }),
            ev('a.4', 'ticket.updated', { ticket: sum, changes: { labels: { old: ['a', 'b'], new: ['b', 'c'] },
              blocked_by: { old: ['DEMO-1'], new: [] }, description: { changed: true }, assignee: { old: 'qa', new: null } } }),
            ev('a.5', 'comment.created', { ticket: sum, comment: { id: 3, body: 'done **now**' } }),
            ev('a.6', 'ticket.created', { backfilled: true, status: 'backlog' }, undefined, 'claude', 'DEMO-2'),
            { ...ev('a.7', 'release.created', { name: 'v0.3', tickets: ['DEMO-4'] }), subject: { type: 'release', key: 'DEMO/v0.3' } },
          ];
          print(JSON.stringify(all.map(e => eventChanges(e).map(c => [c.ticket, c.title, c.type, c.actor, c.field, strip(describe(c))]))));""")
        a = ["DEMO-4", "Then", "bug", "senior-developer-a"]
        self.assertEqual(out, [
            [a + ["created", "Created in Backlog"]],
            [a + ["status", "In Test → Done"]],
            [a + ["release", "Release v0.3"], a + ["status", "Done → Released"]],  # newest first, as a list reads
            [a + ["assignee", "Unassigned"], a + ["description", "Edited the description"],
             a + ["blocked_by", "No longer blocked"], a + ["labels", "Labels +c a"]],
            [a + ["comment", "done now"]],
            [["DEMO-2", "", "", "claude", "created", "Created in Backlog"]],   # backfilled: no ticket summary
            [],                                                                # not a ticket event: not in the feed
        ])

    def test_titles_are_the_tickets_current_ones(self):
        out = self.js(self.EVENTS + r"""
          state.boardData = { columns: [{ tickets: [{ key: 'DEMO-4', title: 'Now', type: 'story' }] }] };
          const list = [...eventChanges(ev('a.3', 'ticket.created', { ticket: { ...sum, key: 'DEMO-9', title: 'Nine' } }, undefined, 'x', 'DEMO-9')),
                        ...eventChanges(ev('a.2', 'ticket.moved', { ticket: sum, from: 'a', to: 'b' })),
                        ...eventChanges(ev('a.1', 'ticket.created', { backfilled: true, status: 'a' }, undefined, 'x', 'DEMO-9'))];
          fillTitles(list);
          print(JSON.stringify(list.map(e => [e.ticket, e.title, e.type])));""")
        self.assertEqual(out, [["DEMO-9", "Nine", "bug"], ["DEMO-4", "Now", "story"], ["DEMO-9", "Nine", "bug"]])

    def test_pages_until_seen_or_limit(self):
        out = self.js(self.EVENTS + r"""
          const asked = [];
          const pages = { '': { items: [ev('a.9', 'ticket.moved', { ticket: sum, from: 'a', to: 'b' }, '2026-11-12T10:09:00Z', 'web'),
                                        ev('a.8', 'ticket.updated', { ticket: sum, changes: { title: { old: 'x', new: 'y' }, priority: { old: 'low', new: 'high' } } }, '2026-11-12T10:08:00Z')],
                                next_cursor: 'a.8', has_more: true },
                          'a.8': { items: [], next_cursor: 'a.5', has_more: true },   // a short page while has_more (E4)
                          'a.5': { items: [ev('a.5', 'comment.created', { ticket: sum, comment: { id: 1, body: 'hi' } }, '2026-11-12T10:05:00Z'),
                                           ev('a.4', 'comment.created', { ticket: sum, comment: { id: 2, body: 'old' } }, '2026-11-12T10:04:00Z')],
                                   next_cursor: 'a.4', has_more: false } };
          fetch = async url => { asked.push(url); const before = (url.match(/before=([^&]+)/) || [])[1] || '';
                                 return { ok: true, status: 200, json: async () => pages[before] }; };
          (async () => {
            const since = await feedEntries({ project: 'DEMO', limit: 500, since: '2026-11-12T10:04:00Z' });
            const capped = await feedEntries({ project: 'DEMO', actor: 'senior-developer-a', limit: 2 });
            return { since: since.map(e => [e.field, e.actor]), capped: capped.map(e => e.field), first: asked[0], n: asked.length };
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out["since"], [["status", "web"], ["priority", "senior-developer-a"], ["title", "senior-developer-a"],
                                        ["comment", "senior-developer-a"]])   # stops at the seen time, exclusive
        self.assertEqual(out["capped"], ["status", "priority"])
        self.assertEqual(out["first"], "/api/v1/events?order=desc&project=DEMO&type=ticket.created%2Cticket.moved%2C"
                                       "ticket.updated%2Ccomment.created&limit=200")
        self.assertEqual(out["n"], 4)   # three pages for the first read, one for the capped one

    def test_the_badge_reads_few_pages(self):
        """Rafael's review: the unread badge polls every 5 s, so it reads at most BADGE_PAGES pages, however long
        the feed says it goes on (a quiet project in a busy instance)."""
        out = self.js(self.EVENTS + r"""
          let asked = 0;
          fetch = async () => { asked++; return { ok: true, status: 200, json: async () => ({ items: [], next_cursor: 'a.' + asked, has_more: true }) }; };
          (async () => {
            await feedEntries({ project: 'DEMO', limit: 500, since: '2026-01-01T00:00:00Z', pages: BADGE_PAGES });
            const badge = asked; asked = 0;
            await feedEntries({ project: 'DEMO', limit: 300 });
            return [BADGE_PAGES, badge, asked];
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out, [3, 3, 20])
        self.assertIn("pages: BADGE_PAGES", module_path("feed").read_text().split("async function loadUnread")[1].split("function showBadge")[0])


class TicketWriteTests(UiLogicTestCase):
    """TKT-106 G4: the ticket form's comma fields go to v1 as arrays (ticket-dialog.js writeValue)."""
    MODULES = ("ticket-dialog",)

    def test_form_values_as_v1_takes_them(self):
        out = self.js(r"""print(JSON.stringify([writeValue('labels', ' ui, , Bug '), writeValue('labels', ''),
          writeValue('blocked_by', 'demo-1, DEMO-2,'), writeValue('blocked_by', ''), writeValue('parent', ' demo-3 '),
          writeValue('parent', ''), writeValue('title', 'Keep, commas'), writeValue('assignee', '')]));""")
        self.assertEqual(out, [["ui", "Bug"], [], ["DEMO-1", "DEMO-2"], [], "DEMO-3", None, "Keep, commas", ""])


class DragDropTests(UiLogicTestCase):
    """TKT-17, TKT-133: where a dropped card lands and the move it sends (dragdrop.js)."""
    MODULES = ("dragdrop",)

    def test_drop_position(self):
        out = self.js(r"""
          // three cards 40 px tall at y = 0, 40, 80 in a Backlog zone, plus the dragged one
          const card = (key, top) => ({ dataset: { key }, getBoundingClientRect: () => ({ top, height: 40 }) });
          const zone = { dataset: { status: 'backlog' },
                         querySelectorAll: () => [card('DEMO-1', 0), card('DEMO-9', 40), card('DEMO-2', 80), card('DEMO-3', 120)] };
          const at = y => { const r = insertAt(zone, 'DEMO-9', y); return [r.cards.map(c => c.dataset.key), r.idx]; };
          state.boardData = { columns: [{ tickets: [{ key: 'DEMO-1', status: 'backlog', position: 1 },
            { key: 'DEMO-2', status: 'backlog', position: 2 }, { key: 'DEMO-3', status: 'backlog', position: 4 },
            { key: 'DEMO-9', status: 'in_progress', position: 7 }] }] };
          const sent = [];
          fetch = async (url, init) => {  // the move goes out; the board reload after it fails, so boardData stays
            sent.push([url, init.method, init.body && JSON.parse(init.body)]);
            if (url.includes('/board')) throw new TypeError('offline');
            return { ok: true, json: async () => (init.method === 'GET' ? { items: [], next_cursor: null } : {}) }; };
          (async () => {
            const r = { top: at(5), middle: at(70), end: at(500) };
            await dropCard('DEMO-9', zone, 100);       // between DEMO-2 (2) and DEMO-3 (4)
            await dropCard('DEMO-9', zone, -10);       // before DEMO-1 (1)
            await dropCard('DEMO-9', zone, 500);       // after DEMO-3 (4)
            r.sent = sent.filter(s => s[1] === 'PATCH');
            return r;
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out["top"], [["DEMO-1", "DEMO-2", "DEMO-3"], 0])  # the dragged card itself is skipped
        self.assertEqual(out["middle"], [["DEMO-1", "DEMO-2", "DEMO-3"], 1])
        self.assertEqual(out["end"], [["DEMO-1", "DEMO-2", "DEMO-3"], 3])
        self.assertEqual(out["sent"], [
            ["/api/v1/tickets/DEMO-9", "PATCH", {"status": "backlog", "position": 3, "actor": "web"}],
            ["/api/v1/tickets/DEMO-9", "PATCH", {"status": "backlog", "position": 0, "actor": "web"}],
            ["/api/v1/tickets/DEMO-9", "PATCH", {"status": "backlog", "position": 5, "actor": "web"}]])

    def test_a_signed_in_move_names_no_actor(self):
        """TKT-245, ADR-0017 §8: with a session the change is the user's (principal = username, agent = null), so the
        page sends no `actor`; the server would store "web" as the agent otherwise."""
        out = self.js(r"""
          state.me = { principal: 'alice', scope: 'write', auth: 'session', user: { username: 'alice', display_name: '', role: 'member' } };
          state.boardData = { columns: [{ tickets: [{ key: 'DEMO-9', status: 'in_progress', position: 7 }] }] };
          const sent = [];
          fetch = async (url, init) => {
            sent.push([url, init.method, init.body && JSON.parse(init.body)]);
            if (url.includes('/board')) throw new TypeError('offline');
            return { ok: true, json: async () => (init.method === 'GET' ? { items: [], next_cursor: null } : {}) }; };
          moveToStatus('DEMO-9', 'done').then(() => print(JSON.stringify(sent.filter(s => s[1] === 'PATCH'))));""")
        self.assertEqual(out, [["/api/v1/tickets/DEMO-9", "PATCH", {"status": "done"}]])


class ApiTests(UiLogicTestCase):
    """TKT-132: api.js is the only code that talks to the server. TKT-106: it talks to the public /api/v1 only,
    reads the v1 error envelope, 204s and cursor pages."""
    MODULES = ("api",)
    # A fake server: `routes` maps a URL to [status, body]; every request is logged in `calls`.
    FAKE = r"""
      const calls = [];
      const routes = {};
      fetch = async (url, init) => {
        calls.push([url, init.method, init.body ? JSON.parse(init.body) : null]);
        const [status, body] = routes[url] || [404, { error: { code: 'not_found', message: 'no route ' + url, request_id: 'r1' } }];
        return { ok: status < 300, status, statusText: 'HTTP ' + status,
                 json: async () => { if (body === undefined) throw new SyntaxError('no JSON'); return body; } };
      };
    """

    def test_requests_go_to_v1(self):
        out = self.js(self.FAKE + r"""
          routes['/api/v1/tickets/DEMO-1'] = [200, { fine: true }];
          routes['/api/v1/tickets/DEMO-2?actor=web'] = [204, undefined];
          routes['/api/v1/bad'] = [400, { error: { code: 'validation_failed', message: 'title is required', field: 'title', request_id: 'r2' } }];
          routes['/api/v1/down'] = [502, undefined];
          (async () => {
            const got = await api('PATCH', '/tickets/DEMO-1', { status: 'done', actor: 'web' });
            const gone = await api('DELETE', '/tickets/DEMO-2?actor=web');
            const errs = [];
            for (const p of ['/bad', '/down']) { try { await api('POST', p, {}); } catch (e) { errs.push(e.message); } }
            return { got, gone, errs, calls };
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out["got"], {"fine": True})
        self.assertIsNone(out["gone"])  # 204: no body to parse
        self.assertEqual(out["errs"], ["title is required", "HTTP 502"])  # the envelope's message, else the status
        self.assertEqual(out["calls"], [
            ["/api/v1/tickets/DEMO-1", "PATCH", {"status": "done", "actor": "web"}],
            ["/api/v1/tickets/DEMO-2?actor=web", "DELETE", None],
            ["/api/v1/bad", "POST", {}], ["/api/v1/down", "POST", {}]])

    def test_lists_follow_the_cursor(self):
        out = self.js(self.FAKE + r"""
          routes['/api/v1/workflows?project=DEMO&limit=200'] = [200, { items: [1, 2], next_cursor: 'c1' }];
          routes['/api/v1/workflows?project=DEMO&limit=200&cursor=c1'] = [200, { items: [3], next_cursor: null }];
          routes['/api/v1/projects?archived=true&limit=200'] = [200, { items: [{ key: 'OLD' }], next_cursor: null }];
          (async () => ({ all: await apiAll('/workflows?project=DEMO'), projects: await listProjects(true) }))()
            .then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out["all"], [1, 2, 3])
        self.assertEqual(out["projects"], [{"key": "OLD"}])  # archived=true: v1 takes no 1 (G7)

    def test_board_columns_are_read_to_the_end(self):
        """G3: v1 caps a board column at per_column; the page follows the column's cursor through listTickets, and
        reads the releases (no longer on the board) from listReleases."""
        out = self.js(self.FAKE + r"""
          const tk = n => ({ key: 'DEMO-' + n });
          routes['/api/v1/projects/DEMO/board?per_column=200'] = [200, { project: { key: 'DEMO' }, columns: [
            { status: 'backlog', count: 1, tickets: [tk(1)], next_cursor: null },
            { status: 'released', count: 3, tickets: [tk(2)], next_cursor: 'r1' }] }];
          routes['/api/v1/projects/DEMO/tickets?status=released&sort=position&limit=200&cursor=r1'] = [200, { items: [tk(3)], next_cursor: 'r2' }];
          routes['/api/v1/projects/DEMO/tickets?status=released&sort=position&limit=200&cursor=r2'] = [200, { items: [tk(4)], next_cursor: null }];
          routes['/api/v1/projects/DEMO/releases?limit=200'] = [200, { items: [{ name: 'v1', ticket_count: 3 }], next_cursor: null }];
          loadBoardView('DEMO').then(b => print(JSON.stringify({ cols: b.columns.map(c => [c.status, c.tickets.map(t => t.key), c.next_cursor]),
                                                                   releases: b.releases.map(r => r.name) })));""")
        self.assertEqual(out["cols"], [["backlog", ["DEMO-1"], None], ["released", ["DEMO-2", "DEMO-3", "DEMO-4"], None]])
        self.assertEqual(out["releases"], ["v1"])

    def test_capped_columns_load_in_parallel_without_duplicates(self):
        """Rafael's review: the capped columns are read side by side, and a ticket that moved between the board read
        and a page read shows once (its first sighting)."""
        out = self.js(self.FAKE + r"""
          const tk = n => ({ key: 'DEMO-' + n });
          routes['/api/v1/projects/DEMO/board?per_column=200'] = [200, { project: { key: 'DEMO' }, columns: [
            { status: 'backlog', count: 2, tickets: [tk(1)], next_cursor: 'b1' },
            { status: 'done', count: 2, tickets: [tk(5)], next_cursor: 'd1' }] }];
          routes['/api/v1/projects/DEMO/releases?limit=200'] = [200, { items: [], next_cursor: null }];
          routes['/api/v1/projects/DEMO/tickets?status=backlog&sort=position&limit=200&cursor=b1'] = [200, { items: [tk(5), tk(2)], next_cursor: null }];
          routes['/api/v1/projects/DEMO/tickets?status=done&sort=position&limit=200&cursor=d1'] = [200, { items: [tk(6)], next_cursor: null }];
          let inFlight = 0, most = 0;
          const plain = fetch;
          fetch = async (url, init) => { inFlight++; most = Math.max(most, inFlight); await null; await null;
                                         try { return await plain(url, init); } finally { inFlight--; } };
          loadBoardView('DEMO').then(b => print(JSON.stringify({ cols: b.columns.map(c => c.tickets.map(t => t.key)), most })));""")
        self.assertEqual(out["cols"], [["DEMO-1", "DEMO-2"], ["DEMO-5", "DEMO-6"]])
        self.assertGreaterEqual(out["most"], 2)

    def test_failures_carry_status_and_creates_carry_an_idempotency_key(self):
        out = self.js(self.FAKE + r"""
          routes['/api/v1/projects/DEMO/tickets'] = [201, { key: 'DEMO-1' }];
          const heads = [];
          const plain = fetch;
          fetch = async (url, init) => { heads.push(init.headers); return plain(url, init); };
          // node's globalThis.crypto is a getter: assigning it throws, so only add a stub where it's missing (jsc)
          if (!globalThis.crypto) globalThis.crypto = { getRandomValues: a => a.map((_, i) => i * 17) };
          (async () => {
            const key = newIdempotencyKey(), other = newIdempotencyKey();
            await api('POST', '/projects/DEMO/tickets', { title: 't' }, { idempotencyKey: key });
            let e = null; try { await api('GET', '/projects/GONE'); } catch (x) { e = x; }
            return { key, heads, err: [e instanceof ApiFailure, e.status, e.code, e.message] };
          })().then(r => print(JSON.stringify(r)));""")
        self.assertRegex(out["key"], r"^[0-9a-f]{32}$")
        self.assertEqual(out["heads"][0], {"Content-Type": "application/json", "Idempotency-Key": out["key"]})
        self.assertEqual(out["heads"][1], {"Content-Type": "application/json"})   # only when asked for
        self.assertEqual(out["err"], [True, 404, "not_found", "no route /api/v1/projects/GONE"])

    def test_only_a_missing_project_closes_the_board(self):
        """Rafael's review: a 404 closes the open project; a 503, a 410 or being offline keeps it for the next try."""
        out = self.js(r"""print(JSON.stringify([new ApiFailure('gone', 404, 'not_found'), new ApiFailure('busy', 503, 'unavailable'),
          new ApiFailure('old cursor', 410, 'cursor_expired'), new TypeError('offline')].map(boardGone)));""", ("api", "board"))
        self.assertEqual(out, [True, False, False, False])

    def test_ticket_detail_and_attribution(self):
        out = self.js(self.FAKE + r"""
          routes['/api/v1/tickets/DEMO-1'] = [200, { key: 'DEMO-1', title: 'T', created_by: { principal: 'local', agent: 'web' } }];
          routes['/api/v1/tickets/DEMO-1/comments?limit=200'] = [200, { items: [{ id: 1, body: 'hi' }], next_cursor: null }];
          routes['/api/v1/tickets/DEMO-1/history?limit=200'] = [200, { items: [{ id: 7, field: 'created' }], next_cursor: null }];
          getTicketDetail('DEMO-1').then(t => print(JSON.stringify({ title: t.title, comments: t.comments.length, history: t.history[0].field,
            names: [actorName(t.created_by), actorName({ principal: 'ci-bot', agent: null }), actorName({ principal: null, agent: null }), actorName(null)] })));""")
        self.assertEqual(out, {"title": "T", "comments": 1, "history": "created", "names": ["web", "ci-bot", "", ""]})

    def test_no_fetch_outside_api_js(self):
        """Every request goes through api.js (TKT-132); test_openapi_spec.py checks each call against the v1 spec."""
        scripts = sorted((ROOT / "static").rglob("*.js"))
        self.assertIn(JS_DIR / "api.js", scripts)
        net = r"\bfetch\s*\(|XMLHttpRequest|navigator\.sendBeacon|new\s+EventSource|new\s+WebSocket"
        hits = {str(p.relative_to(ROOT)): re.findall(net, p.read_text()) for p in scripts}
        self.assertEqual({k: v for k, v in hits.items() if v and k != "static/js/api.js"}, {})
        self.assertEqual(hits["static/js/api.js"], ["fetch("], "and api.js itself has the one fetch")
        self.assertNotIn("fetch(", (ROOT / "static" / "index.html").read_text())


def lesto_cli():
    """bin/lesto as a module (stdlib only; nothing runs on import), for agent_snippet()."""
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("lesto_cli_for_tests", str(ROOT / "bin" / "lesto"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


SNIPPET_FIXTURES = ROOT / "tests" / "fixtures" / "snippet_projects.json"


class SnippetTests(UiLogicTestCase):
    """TKT-73, Rafael's ruling (a): the web UI's agentSnippet() (snippet.js) is a port of agent_snippet() in
    bin/lesto, the source of truth. Both run on the same fixtures here and must agree byte for byte, trailing
    newline and the → included. The expected text is never written down a second time."""
    MODULES = ("snippet",)

    def test_js_and_python_agree_on_every_fixture(self):
        projects = json.loads(SNIPPET_FIXTURES.read_text())["projects"]
        self.assertGreaterEqual(len(projects), 10)
        out = self.js(f"print(JSON.stringify({json.dumps(projects)}.map(p => agentSnippet(p))));")
        agent_snippet = lesto_cli().agent_snippet
        for p, js in zip(projects, out):
            with self.subTest(p["case"]):
                self.assertEqual(js, agent_snippet(p))
        default = agent_snippet(projects[0])
        self.assertTrue(default.endswith(".\n") and " → " in default)  # the fixtures reach the interesting parts
        self.assertEqual(len({agent_snippet(p) for p in projects}), len(projects), "every fixture gives its own text")

    def test_the_module_is_pure(self):
        """No DOM, no requests, no state, no imports: the dialog in workflows.js gives it the project."""
        code = re.sub(r"/\*[\s\S]*?\*/|//.*", "", module_path("snippet").read_text())  # comments may say "state"
        self.assertEqual(module_imports(module_path("snippet")), [])
        for word in ("document", "fetch(", "state.", "localStorage", "window", "navigator"):
            self.assertNotIn(word, code)


class SnippetAdapterTests(ServerTestCase):
    """TKT-73: the onboarding guide builds the snippet from the project it holds, an entry of v1's listProjects
    (TKT-106: the UI is on /api/v1); on a real server that gives the same snippet as the CLI's getProject."""

    def test_listed_project_gives_the_cli_snippet(self):
        if not ENGINE:
            self.skipTest("no JavaScript shell found")
        self.project("OPS", name="Ops")
        body = {"name": "Support", "actor": "admin", "statuses": [
            {"label": "New"}, {"label": "Triage", "kind": "active"}, {"label": "Fixing", "kind": "active"},
            {"label": "Fixed", "kind": "finished"}]}
        wf = self.srv.ok("POST", "/api/v1/workflows", body)
        self.srv.ok("PUT", "/api/v1/projects/OPS/workflow", {"workflow": wf["id"], "actor": "admin"})
        self.project("DEF", name="Default one")
        listed = self.srv.get("/api/v1/projects?archived=true")["items"]
        agent_snippet = lesto_cli().agent_snippet
        for key in ("OPS", "DEF"):
            with self.subTest(key):
                v1 = self.srv.get(f"/api/v1/projects/{key}")
                entry = next(p for p in listed if p["key"] == key)
                out, err = run_js(f"print(JSON.stringify(agentSnippet({json.dumps(entry)})));", ENGINE,
                                  ("api", "snippet"))
                self.assertIsNone(err, err)
                self.assertEqual(out, agent_snippet(v1))


def github_slug(heading):
    """GitHub's anchor for a Markdown heading: lower case, punctuation dropped, spaces to hyphens."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


class OnboardingTests(UiLogicTestCase):
    """TKT-72: the first-run guide (onboarding.js). Three steps (project, agent, CLAUDE.md block), each ticked by
    what the board can see; it shows on its own only on a first run, and Help brings it back next to Feedback."""
    MODULES = ("onboarding", "snippet", "api")
    FIXTURES = r"""
      // v1 shapes (TKT-106): created_by is an attribution; '' stands for a request that named no agent
      const tk = (key, agent, created_at = '2026-11-01T10:00:00Z') => ({ key, created_by: { principal: 'local', agent: agent || null }, created_at });
      const proj = { key: 'DEMO', name: 'Demo <shop>', workflow: { id: 1, name: 'Default' }, description: '',
        statuses: state.META.ui.statuses };
    """

    def test_steps_tick_by_what_the_board_sees(self):
        out = self.js(self.FIXTURES + r"""
          const s = (projects, tickets, copied = false) => guideSteps({ projects, tickets, copied }).map(x => x.done);
          print(JSON.stringify({
            empty: s(0, []), project: s(1, []), webOnly: s(1, [tk('DEMO-1', ''), tk('DEMO-2', 'web')]),
            agent: s(1, [tk('DEMO-1', ''), tk('DEMO-2', 'backend-developer')]), copied: s(1, [], true),
            ids: guideSteps({ projects: 0, tickets: [], copied: false }).map(x => x.id),
            first: firstAgentTicket([tk('DEMO-3', 'claude', '2026-11-03T00:00:00Z'), tk('DEMO-2', 'qa', '2026-11-02T00:00:00Z'),
                                     tk('DEMO-1', 'web', '2026-11-01T00:00:00Z')]).key,
            none: firstAgentTicket([tk('DEMO-1', '')]) }));""")
        self.assertEqual(out["ids"], ["project", "agent", "snippet"])
        self.assertEqual(out["empty"], [False, False, False])
        self.assertEqual(out["project"], [True, False, False])
        self.assertEqual(out["webOnly"], [True, False, False], "tickets made on the board are not an agent's")
        self.assertEqual(out["agent"], [True, True, True], "an agent's ticket ticks steps 2 and 3")
        self.assertEqual(out["copied"], [True, False, True], "copying the block ticks step 3 only")
        self.assertEqual(out["first"], "DEMO-2", "the oldest ticket an agent made")
        self.assertIsNone(out["none"])

    def test_shows_on_its_own_only_on_a_first_run(self):
        out = self.js(self.FIXTURES + r"""
          const a = (projects, tickets, dismissed = false, archived = false) => guideAutoShows({ projects, tickets, dismissed, archived });
          print(JSON.stringify([a(0, []), a(1, []), a(1, [tk('DEMO-1', 'web')]), a(1, [tk('DEMO-1', 'claude')]),
                                a(2, []), a(0, [], true), a(1, [], true), a(1, [], false, true)]));""")
        self.assertEqual(out, [True, True, True, False, False, False, False, False])

    def test_key_suggestion_fits_the_server_rule(self):
        out = self.js(r"""print(JSON.stringify(['Acme', 'Demo Shop', 'ab', 'x', '', '  ', '42 things', 'Café Crème',
          'one two three four five six seven eight nine ten eleven', 'Demo-Shop!'].map(suggestKey)));""")
        self.assertEqual(out, ["ACME", "DS", "AB", "", "", "", "", "CC", "OTTFFSSENT", "DEMOSHOP"[:4]])
        for key in filter(None, out):
            self.assertRegex(key, r"^[A-Z][A-Z0-9]{1,9}$")

    def test_mcp_line_matches_the_docs_and_names_a_non_default_board(self):
        out = self.js(r"""print(JSON.stringify({ local: mcpAddLine('http://127.0.0.1:7777'), host: mcpAddLine('http://localhost:7777'),
          none: mcpAddLine(), tls: mcpAddLine('https://localhost:7777'), other: mcpAddLine('https://board.example.ts.net'), docs: CLIENT_DOCS, url: MCP_DOCS_URL }));""")
        docs = (ROOT / "docs" / "mcp.md").read_text()
        self.assertIn(out["local"], docs, "the guide shows the line docs/mcp.md documents")
        self.assertEqual(out["host"], out["local"])
        self.assertEqual(out["none"], out["local"])
        self.assertIn("-e LESTO_URL=https://localhost:7777 ", out["tls"], "the default is plain http")
        self.assertEqual(out["other"], "claude mcp add --scope user lesto -e LESTO_ACTOR=claude "
                                       "-e LESTO_URL=https://board.example.ts.net -- lesto mcp")
        anchors = {github_slug(h) for h in re.findall(r"^#{2,3} (.+)$", docs, re.M)}
        for name, anchor in out["docs"]:
            with self.subTest(name):
                self.assertIn(anchor, anchors, "each client link points at a heading of docs/mcp.md")
        self.assertTrue(out["url"].endswith("/blob/main/docs/mcp.md"))

    def test_mcp_command_fits_how_the_server_is_installed(self):
        """TKT-285: a clone has no `lesto` command, so `-- lesto mcp` failed there. The server says how it is
        installed (GET /meta, ui.mcp) and the guide shows that install's command; without it, both."""
        out = self.js(r"""const pkg = { install: 'package', command: ['lesto', 'mcp'] };
          const clone = { install: 'checkout', command: ['python3', '/srv/clones/lesto/mcp_server.py'] };
          const L = 'http://127.0.0.1:7777';
          print(JSON.stringify({ pkg: mcpSetup(L, pkg), clone: mcpSetup(L, clone), port: mcpSetup('http://localhost:7788', clone),
            spaced: mcpSetup(L, { install: 'checkout', command: ['python3', "/srv/My Projects/it's/mcp_server.py"] }),
            remote: [mcpSetup('https://board.example.ts.net', clone), mcpSetup('http://192.168.1.5:7777', pkg), mcpSetup('http://[::1]:7777', pkg), mcpSetup('', pkg)].map(s => s.remote),
            unknown: [null, undefined, {}, { install: 'checkout' }, { install: 'package' }, { command: ['lesto', 'mcp'] },
                      { install: 'zip', command: ['lesto', 'mcp'] }, { install: 'package', command: [] },
                      { install: 'package', command: 'lesto mcp' }, { install: 'checkout', command: ['python3', ''] },
                      { install: 'checkout', command: ['python3', 7] }].map(m => mcpSetup(L, m)) }));""")
        add = "claude mcp add --scope user lesto -e LESTO_ACTOR=claude"
        self.assertEqual(out["pkg"], {"known": True, "remote": False, "cmds": [{"kind": "package", "line": f"{add} -- lesto mcp"}]})
        self.assertEqual(out["clone"], {"known": True, "remote": False, "cmds": [
            {"kind": "checkout", "line": f"{add} -- python3 /srv/clones/lesto/mcp_server.py"}]})
        self.assertEqual(out["port"]["cmds"][0]["line"],
                         f"{add} -e LESTO_URL=http://localhost:7788 -- python3 /srv/clones/lesto/mcp_server.py")
        self.assertFalse(out["port"]["remote"], "another port on this machine is still this machine")
        line = out["spaced"]["cmds"][0]["line"]
        self.assertEqual(shlex.split(line)[-2:], ["python3", "/srv/My Projects/it's/mcp_server.py"],
                         "a path with a space or a quote reaches the shell as one argument")
        self.assertEqual(out["remote"], [True, True, False, False])
        both = {"known": False, "remote": False, "cmds": [
            {"kind": "package", "line": f"{add} -- lesto mcp"},
            {"kind": "checkout", "line": f"{add} -- python3 /path/to/lesto/mcp_server.py"}]}
        for i, got in enumerate(out["unknown"]):
            with self.subTest(unknown=i):
                self.assertEqual(got, both)
        docs = (ROOT / "docs" / "mcp.md").read_text()
        for cmd in both["cmds"]:
            self.assertIn(cmd["line"], docs, "both lines are the ones docs/mcp.md documents")

    def test_guide_shows_one_command_or_both_with_a_reason(self):
        """TKT-285: one command and a note when the install is known; both, each labelled, when it is not."""
        out = self.js(r"""const pkg = { install: 'package', command: ['lesto', 'mcp'] };
          const clone = { install: 'checkout', command: ['python3', '/srv/<lesto>/mcp_server.py'] };
          const L = 'http://127.0.0.1:7777', R = 'https://board.example.ts.net';
          print(JSON.stringify({ pkg: mcpHtml(mcpSetup(L, pkg)), clone: mcpHtml(mcpSetup(L, clone)), both: mcpHtml(mcpSetup(L)),
            pkgRemote: mcpHtml(mcpSetup(R, pkg)), cloneRemote: mcpHtml(mcpSetup(R, clone)), bothRemote: mcpHtml(mcpSetup(R)) }));""")
        text = lambda html: html_lib.unescape(re.sub(r"<[^>]+>", "", html))
        for name in ("pkg", "clone", "pkgRemote", "cloneRemote"):
            with self.subTest(name):
                html = out[name]
                self.assertEqual(html.count('class="gs-cmd"'), 1)
                self.assertEqual(html.count('data-copy="mcp"'), 1)
                self.assertIn('<code id="guideMcp">', html)
                self.assertNotIn("gs-which", html)
                self.assertEqual(html.count('class="gs-note"'), 1)
        self.assertIn("-- lesto mcp", text(out["pkg"]))
        self.assertIn("pipx ensurepath", out["pkg"])
        self.assertIn("uvx lesto mcp", out["pkg"])
        self.assertNotIn("mcp_server.py", out["pkg"])
        self.assertIn("-- python3 '/srv/<lesto>/mcp_server.py'", text(out["clone"]), "quoted for the shell")
        self.assertIn("/srv/&lt;lesto&gt;/mcp_server.py", out["clone"], "the server's path is escaped")
        self.assertNotIn("-- lesto mcp", text(out["clone"]), "a clone is never told to run `lesto mcp`")
        self.assertIn("clone of the repository", out["clone"])
        self.assertNotIn("another machine", out["pkg"] + out["clone"])
        self.assertIn("another machine", out["pkgRemote"])
        self.assertIn("The path is on the machine that runs this board", out["cloneRemote"])
        for name in ("both", "bothRemote"):
            with self.subTest(name):
                html = out[name]
                self.assertEqual(html.count('class="gs-cmd"'), 2)
                self.assertEqual(html.count('class="gs-which"'), 2)
                self.assertIn("Which one depends on how Lesto is installed", html)
                self.assertIn('<code id="guideMcp">', html)
                self.assertIn('<code id="guideMcp1">', html)
                self.assertIn('data-copy="mcp" aria-label="Copy the command for an installed package"', html)
                self.assertIn('data-copy="mcp1" aria-label="Copy the command for a clone of the repository"', html)
                self.assertLess(text(html).index("-- lesto mcp"), text(html).index("-- python3 /path/to/lesto/mcp_server.py"))
        self.assertIn("LESTO_URL=https://board.example.ts.net", out["bothRemote"])
        onboarding = module_path("onboarding").read_text()
        self.assertIn("mcp: mcpSetup(location.origin, state.META?.ui?.mcp)", onboarding, "the guide asks the server")
        self.assertIn("m.mcp.cmds[Number(n)].line", onboarding, "each Copy button copies its own command")

    def test_feedback_and_help_menu(self):
        out = self.js(r"""print(JSON.stringify({ repo: REPO_URL, plain: feedbackUrl(null), full: feedbackUrl({ version: '0.4.0', build: 'abc' }),
          menu: helpMenuHtml(feedbackUrl({ version: '0.4.0' })) }));""")
        homepage = re.search(r'^Homepage = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M).group(1)
        self.assertEqual(out["repo"], homepage, "one home for the project: pyproject.toml's")
        self.assertEqual(out["plain"], homepage + "/issues/new")
        self.assertTrue(out["full"].startswith(homepage + "/issues/new?body="))
        self.assertIn("Lesto%200.4.0%20(build%20abc)", out["full"])
        self.assertIn('id="helpGuide">Connect an agent</button>', out["menu"])
        self.assertRegex(out["menu"], r'<a role="menuitem" href="[^"]+/issues/new[^"]*" target="_blank" rel="noopener" id="helpFeedback">Feedback')
        self.assertEqual(out["menu"].count('role="menuitem"'), 3)

    def test_guide_html_per_place(self):
        out = self.js(self.FIXTURES + r"""
          const g = (place, project, tickets, copied = false) => guideHtml({ place, project, mcp: mcpSetup('', { install: 'package', command: ['lesto', 'mcp'] }),
            snippet: project ? agentSnippet(project) : '', agentTicket: firstAgentTicket(tickets),
            steps: guideSteps({ projects: project ? 1 : 0, tickets, copied }) });
          print(JSON.stringify({ empty: g('empty', null, []), board: g('board', proj, []),
            dialog: g('dialog', proj, [tk('DEMO-7', '<agent>')]), snippet: agentSnippet(proj) }));""")
        empty, board, dialog = out["empty"], out["board"], out["dialog"]
        # (1) the empty board: the inline form, nothing to copy for step 3 yet, a way to the drawer on phones
        self.assertIn('id="guideForm"', empty)
        for field in ('name="name" required', 'name="key" required', 'name="path"'):
            self.assertIn(field, empty)
        self.assertIn("0 of 3 done", empty)
        self.assertIn("Create a project first", empty)
        self.assertNotIn('data-copy="snippet"', empty)
        self.assertIn('id="guideMenuBtn"', empty)
        self.assertIn('id="guideHide"', empty)
        # (2) a first project's board: step 1 ticked, the command and the block to copy
        self.assertNotIn('id="guideForm"', board)
        self.assertIn("1 of 3 done", board)
        self.assertIn('<li class="gs done" data-step="project">', board)
        self.assertIn('<li class="gs todo" data-step="agent">', board)
        self.assertIn("Demo &lt;shop&gt;", board, "names are escaped")
        self.assertIn('data-copy="mcp"', board)
        self.assertIn('claude mcp add <span class="nw">--scope</span> user lesto', board)
        snippet = out["snippet"].replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;").replace("'", "&#39;")
        self.assertIn(snippet, board, "step 3 shows snippet.js's block (TKT-73), not a copy of its own")
        self.assertIn("Ticked when an agent creates its first ticket", board)
        self.assertNotIn('id="guideMenuBtn"', board)
        # (3) Help > Connect an agent: a dialog, everything ticked, who connected
        self.assertIn("3 of 3 done", dialog)
        self.assertIn('id="close"', dialog)
        self.assertNotIn('id="guideHide"', dialog)
        self.assertIn("<b>&lt;agent&gt;</b> created DEMO-7", dialog)
        self.assertNotIn("Ticked when", dialog)
        self.assertEqual(dialog.count('class="gs done"'), 3)

    def test_dialog_never_nests_the_create_form(self):
        """QA bug 2: a <form> inside the dialog's <form> is dropped by the parser, so Create did nothing. The dialog
        wrapper is a <div>; every place has at most the one create form. And an open archived project (off the list)
        counts as a project, so the dialog about it doesn't offer to create one."""
        out = self.js(self.FIXTURES + r"""
          const g = (place, project, listed) => guideHtml({ place, project, mcp: mcpSetup(), snippet: '',
            steps: guideSteps({ projects: projectCount(project, listed), tickets: [], copied: false }) });
          print(JSON.stringify({ counts: [projectCount(null, 0), projectCount(null, 2), projectCount(proj, 0), projectCount(proj, 3)],
            dlgNone: g('dialog', null, 0), dlgArchived: g('dialog', { ...proj, archived: true }, 0), empty: g('empty', null, 0) }));""")
        self.assertEqual(out["counts"], [0, 2, 1, 3])
        for name in ("dlgNone", "dlgArchived", "empty"):
            with self.subTest(name):
                html = out[name]
                self.assertLessEqual(html.count("<form"), 1)
                if "<form" in html:
                    self.assertNotIn("</form>", html[:html.index("<form")], "no form is open around it")
        self.assertTrue(out["dlgNone"].startswith('<div id="guideDlg" class="guide in-dialog dlg-wrap"'))
        self.assertEqual(out["dlgNone"].count("<form"), 1, "the form, not nested in another")
        self.assertNotIn("<form", out["dlgArchived"], "the open archived project is a project: step 1 is done")
        self.assertIn('data-project="DEMO"', out["dlgArchived"])
        self.assertIn("1 of 3 done", out["dlgArchived"])

    def test_command_never_breaks_inside_an_option(self):
        """QA bug 4: at 390px the line broke inside `--`. Options are nowrap spans; the text is unchanged."""
        out = self.js(r"""const line = mcpAddLine('https://board.example.ts.net');
          print(JSON.stringify({ line, html: cmdHtml(line), guide: guideHtml({ place: 'empty', project: null,
            mcp: mcpSetup('https://board.example.ts.net', { install: 'package', command: ['lesto', 'mcp'] }), snippet: '', steps: guideSteps({ projects: 0, tickets: [], copied: false }) }) }));""")
        html = out["html"]
        self.assertIn('<span class="nw">--</span> lesto mcp', html)
        self.assertIn('<span class="nw">--scope</span>', html)
        self.assertEqual(html.count('<span class="nw">-e</span>'), 2)
        self.assertEqual(re.sub(r"<[^>]+>", "", html), out["line"], "only markup was added")
        self.assertIn(f'<code id="guideMcp">{html}</code>', out["guide"])
        self.assertIn(".gs-cmd .nw { white-space: nowrap; }", (ROOT / "static" / "app.css").read_text())

    def test_open_dialog_redraws_when_a_step_ticks(self):
        """QA bug 3: the dialog's state is recomputed on the 5 s refresh; it redraws only when a tick (or the
        agent who connected) changed, so an idle dialog is left alone."""
        out = self.js(self.FIXTURES + r"""
          const sig = (tickets, copied = false) => guideSignature({ steps: guideSteps({ projects: 1, tickets, copied }),
                                                                   agentTicket: firstAgentTicket(tickets) });
          const before = sig([tk('DEMO-1', 'web')]);
          print(JSON.stringify({ same: before === sig([tk('DEMO-1', 'web'), tk('DEMO-2', '')]),
            agent: before !== sig([tk('DEMO-1', 'web'), tk('DEMO-2', 'claude')]), copied: before !== sig([tk('DEMO-1', 'web')], true),
            again: sig([tk('DEMO-2', 'claude')]) === sig([tk('DEMO-2', 'claude'), tk('DEMO-3', 'qa', '2026-11-05T00:00:00Z')]) }));""")
        self.assertEqual(out, {"same": True, "agent": True, "copied": True, "again": True})

    def test_wired_into_the_page(self):
        """The empty board and a first project's board draw the guide; Help sits in the sidebar with its menu."""
        board = module_path("board").read_text()
        self.assertIn("if (mayCreate && emptyGuide()) return;", board)   # a viewer cannot follow it (TKT-245)
        self.assertIn('<div id="guideSlot"></div>', board)
        self.assertIn("boardGuide();", board)
        html = (ROOT / "static" / "index.html").read_text()
        self.assertIn('id="helpBtn"', html)
        self.assertIn('<div id="helpMenu" class="help-menu" role="menu" aria-label="Help" hidden></div>', html)
        self.assertIn("wireHelpMenu();", MAIN.read_text())
        self.assertIn("prefSet(KEYS.snippetCopied(key), '1'); boardGuide();", module_path("workflows").read_text(),
                      "QA bug 1: the snippet dialog's Copy ticks step 3 at once, not at the next board change")
        main = MAIN.read_text()
        self.assertIn("if (!document.hidden && $('#dlg').open) refreshGuideDialog();", main, "QA bug 3: the 5 s refresh")
        self.assertIn("if (closeHelpMenu(true) || closeUserMenu(true)) return;", main, "QA 5: Escape closes only the menu, focus back on Help")
        onboarding = module_path("onboarding").read_text()
        self.assertIn("if (refocus) $('#helpBtn')?.focus();", onboarding)
        self.assertIn("renderEmpty();\n    $('#guideTitle')?.focus();", onboarding, "QA 5: focus lands on the guide")
        self.assertIn('<h2 id="guideTitle" tabindex="-1">', onboarding)
        self.assertIn("refreshGuideDialog();  // the ticks from the server", onboarding, "QA 3: fresh on open")
        css = (ROOT / "static" / "app.css").read_text()
        self.assertIn(".help-menu[hidden] { display: none; }", css)
        self.assertIn("#newProjectBtn, #workflowsBtn, #archivedBtn, #helpBtn { width: 100%;", css, "full-width in the phone drawer")
        self.assertIn(".guide-head .menu-btn { min-width: 44px; min-height: 44px; }", css, "QA 5: a thumb-sized ☰")


class DialogWiringTests(UiLogicTestCase):
    """TKT-166: a click on the backdrop closes the dialog like Escape; typed text that isn't saved is never dropped
    silently (dialog.js, driven here with a stand-in dialog)."""
    MODULES = ("dialog",)
    FAKE = r"""
      const field = (tag, type) => ({ tagName: tag, getAttribute: k => (k === 'type' ? type ?? null : null) });
      const fakeDialog = () => {
        const on = {}, d = { open: true, closed: 0, on, asked: [], answer: true,
          addEventListener(t, f) { on[t] = f; },
          getBoundingClientRect: () => ({ left: 100, right: 500, top: 50, bottom: 450 }),
          close() { d.open = false; d.closed++; on.close?.(); } };
        d.ctl = wireDialog(d, { ask: m => { d.asked.push(m); return d.answer; } });
        d.tap = (x, y, target = d, upTarget = target) => {   // pointerdown then click, as a tap or click does
          on.pointerdown({ target, clientX: x, clientY: y }); on.click({ target: upTarget, clientX: x, clientY: y }); };
        d.type = el => on.input({ target: el });
        d.escape = () => { const e = { prevented: false, preventDefault() { e.prevented = true; } }; on.cancel(e); return e.prevented; };
        return d;
      };
    """

    def test_backdrop_click_closes(self):
        out = self.js(self.FAKE + r"""
          const a = fakeDialog(); a.tap(200, 200);                 // inside the box: stays
          const insideStays = a.open;
          a.tap(20, 20);                                           // on the backdrop: closes, nothing to ask
          const b = fakeDialog(); const inner = field('BUTTON');
          b.tap(200, 200, inner);                                  // a button inside: not the backdrop
          b.on.pointerdown({ target: field('TEXTAREA'), clientX: 200, clientY: 200 });   // select text inside ...
          b.on.click({ target: b, clientX: 20, clientY: 20 });     // ... and let go outside: stays
          print(JSON.stringify({ insideStays, closed: a.closed, asked: a.asked, bOpen: b.open,
                                 escapeClean: fakeDialog().escape() }));""")
        self.assertEqual(out, {"insideStays": True, "closed": 1, "asked": [], "bOpen": True, "escapeClean": False})

    def test_typed_text_is_kept_or_confirmed(self):
        out = self.js(self.FAKE + r"""
          const d = fakeDialog();
          d.type(field('INPUT', 'checkbox')); d.type(field('SELECT'));
          const tickDirty = d.ctl.isDirty();                       // ticks and choices aren't typed text
          d.type(field('TEXTAREA'));
          d.answer = false; d.tap(20, 20);                         // backdrop, "keep my text"
          const kept = d.open;
          const escapeKept = d.escape();                           // Escape asks the same question
          d.answer = true; d.tap(20, 20);                          // backdrop, "discard"
          const e = fakeDialog(); e.type(field('INPUT')); e.ctl.changed();   // a new dialog's content: clean again
          const f = fakeDialog(); f.type(field('INPUT', 'search')); f.close(); // closing (Save, Cancel) resets too
          print(JSON.stringify({ tickDirty, kept, escapeKept, closed: d.closed, asked: d.asked,
                                 freshDirty: e.ctl.isDirty(), afterClose: f.ctl.isDirty(),
                                 fields: [field('TEXTAREA'), field('INPUT'), field('INPUT', 'TEXT'), field('INPUT', 'number'),
                                          field('INPUT', 'color'), field('INPUT', 'radio'), field('SELECT'), null].map(isTextField) }));""")
        self.assertEqual(out["tickDirty"], False)
        self.assertTrue(out["kept"])
        self.assertTrue(out["escapeKept"], "Escape is prevented while the person keeps the text")
        self.assertEqual(out["closed"], 1)
        self.assertEqual(out["asked"], ["Discard what you typed?"] * 3)
        self.assertEqual((out["freshDirty"], out["afterClose"]), (False, False))
        self.assertEqual(out["fields"], [True, True, True, True, False, False, False, False])

    def test_update_note_moves_into_the_open_dialog(self):
        """TKT-167: a modal dialog covers everything on the page, so the update note goes inside it while it is open,
        and back to its place (before #main) when it closes. Moving the note doesn't count as a new dialog."""
        out = self.js(r"""
          const node = name => ({ name, kids: [], parentNode: null,
            prepend(n) { n.parentNode?.kids.splice(n.parentNode.kids.indexOf(n), 1); this.kids.unshift(n); n.parentNode = this; },
            insertBefore(n, ref) { n.parentNode?.kids.splice(n.parentNode.kids.indexOf(n), 1);
              const i = ref ? this.kids.indexOf(ref) : this.kids.length; this.kids.splice(i, 0, n); n.parentNode = this; } });
          const home = node('mainwrap'), main = node('main'), note = node('note'), form = node('form');
          home.insertBefore(node('banner'), null); home.insertBefore(note, null); home.insertBefore(main, null);
          const dlg = Object.assign(node('dlg'), { open: false, on: {}, addEventListener(t, f) { this.on[t] = f; },
                                                    getBoundingClientRect: () => ({ left: 0, right: 0, top: 0, bottom: 0 }) });
          const ctl = wireDialog(dlg, { ask: () => true, note, home, anchor: main });
          const where = () => [note.parentNode.name, note.parentNode.kids.map(k => k.name).join(' ')];
          const log = [where()];
          dlg.kids = [form]; form.parentNode = dlg; dlg.open = true; ctl.observed([{ type: 'attributes' }]);   // showModal
          log.push(where());
          dlg.on.input({ target: { tagName: 'TEXTAREA', getAttribute: () => null } });
          ctl.observed([{ type: 'childList', addedNodes: [note], removedNodes: [] }]);   // the move itself
          log.push(ctl.isDirty());                                                         // typed text survives it
          note.parentNode = null; dlg.kids = [node('form2')];                              // innerHTML: a new dialog
          ctl.observed([{ type: 'childList', addedNodes: dlg.kids, removedNodes: [note, form] }]);
          log.push(where(), ctl.isDirty());
          dlg.open = false; ctl.observed([{ type: 'attributes' }]);                        // closed
          log.push(where());
          print(JSON.stringify(log));""")
        self.assertEqual(out, [["mainwrap", "banner note main"], ["dlg", "note form"], True,
                               ["dlg", "note form2"], False, ["mainwrap", "banner note main"]])

    def test_page_wires_the_dialog(self):
        main = MAIN.read_text()
        self.assertIn("const dialog = wireDialog($('#dlg'), { ask: message => confirm(message), note: $('#updateNote'), "
                      "home: $('#mainwrap'), anchor: $('#main') });", main)
        # TKT-171: the update note's Reload, which sits inside an open dialog since TKT-167, asks like Escape does
        self.assertIn("$('#updateBtn').onclick = () => { if (dialog.mayClose()) location.reload(); };", main)
        self.assertEqual(main.count("location.reload()"), 1, "no other way to reload past the question")


class ArchiveTests(UiLogicTestCase):
    """TKT-161, TKT-140: archived projects in the sidebar, read-only boards, and what deleting costs."""
    MODULES = ("board", "workflows", "ticket-dialog")

    def test_sidebar_filter(self):
        out = self.js(r"""
          const ps = [{ key: 'ACT', name: 'Active', total: 3, archived: false },
                      { key: 'OLD', name: 'Old <b>one</b>', total: 1, archived: true }];
          const html = projectButtonsHtml(ps, 'OLD'), paths = [];
          fetch = async url => { paths.push(url); return { ok: true, status: 200, json: async () => ({ items: [], next_cursor: null }) }; };
          (async () => { await listProjects(false); await listProjects(true);
            print(JSON.stringify({ paths, html, activeOnly: projectButtonsHtml(ps.slice(0, 1), 'ACT') })); })();""",
                      ("board", "api"))
        self.assertEqual(out["paths"], ["/api/v1/projects?limit=200", "/api/v1/projects?archived=true&limit=200"])  # archived ones only when asked for
        html = out["html"]
        self.assertIn('class="proj active archived" data-key="OLD"', html)
        self.assertIn('title="Old &lt;b&gt;one&lt;/b&gt; · 1 ticket · archived" aria-current="page"', html)
        self.assertIn('<span class="arch-tag">archived</span>', html)
        self.assertNotIn("<b>one", html)
        self.assertIn('class="proj " data-key="ACT"', html)
        self.assertNotIn("archived", out["activeOnly"])

    def test_read_only_board_and_tickets(self):
        out = self.js(r"""
          state.projects = [{ key: 'ACT', archived: false }, { key: 'OLD', archived: true }];
          state.boardData = { project: { key: 'ACT', archived: false }, columns: [] };
          const r = { banner: archivedBannerHtml({ archived: true }), none: archivedBannerHtml({ archived: false }),
                      board: isArchivedBoard(), ro: [ticketReadOnly('ACT-1'), ticketReadOnly('OLD-7'), ticketReadOnly('NEW-1')] };
          state.boardData = { project: { key: 'OLD', archived: true }, columns: [] }; state.projects = [];   // opened via its URL
          r.board2 = isArchivedBoard(); r.ro2 = ticketReadOnly('OLD-7');
          print(JSON.stringify(r));""")
        self.assertIn("<b>Archived</b> · read-only", out["banner"])
        self.assertIn('id="unarchiveBtn">Unarchive</button>', out["banner"])
        self.assertIn('role="status"', out["banner"])
        self.assertEqual(out["none"], "")
        self.assertEqual((out["board"], out["ro"], out["board2"], out["ro2"]), (False, [False, True, False], True, True))

    def test_archived_board_offers_no_label_or_workflow_writes(self):
        """TKT-173: the label picker drops Manage… (rename/remove) and project settings lock the workflow switch."""
        out = self.js(r"""
          const flows = [{ id: 1, name: 'Default', visibility: 'all' }, { id: 2, name: 'Triage', visibility: 'selected' }];
          print(JSON.stringify({
            footRo: pickerFootHtml(true), foot: pickerFootHtml(false),
            wfRo: workflowFieldHtml(flows, 2, { key: 'OLD', archived: true }),
            wf: workflowFieldHtml(flows, 2, { key: 'ACT', archived: false }),
            wfNew: workflowFieldHtml(flows, 1) }));""", ("board", "workflows", "filters"))
        self.assertNotIn("pkManage", out["footRo"])
        self.assertIn('id="pkClear">Clear', out["footRo"])        # filtering still works on an archived board
        self.assertIn('id="pkDone"', out["footRo"])
        self.assertIn('<a href="#" id="pkManage">Manage…</a>', out["foot"])
        self.assertIn('<select name="workflow" id="pworkflow" disabled>', out["wfRo"])
        self.assertNotIn("pnewwf", out["wfRo"])
        self.assertIn('id="pmanagewf"', out["wfRo"])               # managing workflows doesn't touch this project
        self.assertIn("unarchive the project to change its workflow", out["wfRo"])
        self.assertIn('<option value="2" selected>Triage</option>', out["wfRo"])
        self.assertIn('<select name="workflow" id="pworkflow">', out["wf"])
        self.assertIn('id="pnewwf"', out["wf"])
        self.assertNotIn("unarchive", out["wf"])
        self.assertIn("(restricted: this project gets access)", out["wfNew"])
        self.assertNotIn("disabled", out["wfNew"])
        src = module_path("workflows").read_text()
        self.assertIn("if (!p.archived && workflow !== undefined && +workflow !== p.workflow.id)", src)   # a disabled select sends nothing
        self.assertIn("${p.archived || !write ? '<span style=\"margin-right:auto\"></span>' : '<button type=\"button\" id=\"plabels\"", src)
        self.assertIn("if ($('#plabels', dlg)) $('#plabels', dlg).onclick", src)   # no button on an archived board or for a viewer

    def test_delete_warning_says_the_key_is_retired(self):
        """TKT-140: deleting retires the key for good (ADR-0009 A.5); archiving is offered instead."""
        out = self.js(r"""
          const text = h => h.replace(/<[^>]+>/g, '').replace(/\s+/g, ' ').trim();
          const act = deleteWarningHtml({ key: 'TKT', total: 12, archived: false }),
                one = deleteWarningHtml({ key: 'ONE', total: 1, archived: false }),
                old = deleteWarningHtml({ key: 'OLD', total: 3, archived: true });
          print(JSON.stringify({ act: text(act), one: text(one), old: text(old), actHtml: act, oldHtml: old }));""")
        self.assertEqual(out["act"], "Delete TKT for good? Its 12 tickets go with it, and the key TKT is retired: no project "
                                     "can ever use it again. Archiving instead keeps every ticket and the key, and only takes "
                                     "the project off the sidebar. Archive insteadDelete TKT for good")
        self.assertIn("Its 1 ticket goes with it", out["one"])
        self.assertIn('class="primary" id="parchive2">Archive instead', out["actHtml"])
        self.assertIn('id="pdelgo">Delete TKT for good', out["actHtml"])
        self.assertNotIn("parchive2", out["oldHtml"])   # already archived: "Keep it" instead
        self.assertIn('id="pkeep">Keep it', out["oldHtml"])
        self.assertIn("the key OLD is retired", out["old"])


ME = {
    "admin": "{ principal: 'alice', scope: 'admin', auth: 'session', user: { username: 'alice', display_name: 'Alice <A>', role: 'admin', must_change_password: false } }",
    "member": "{ principal: 'bob', scope: 'write', auth: 'session', user: { username: 'bob', display_name: '', role: 'member', must_change_password: false } }",
    "viewer": "{ principal: 'vera', scope: 'read', auth: 'session', user: { username: 'vera', display_name: 'Vera', role: 'viewer', must_change_password: false } }",
    "none": "{ principal: 'local', scope: 'admin', auth: 'none', user: null }",
}


class SessionTests(UiLogicTestCase):
    """TKT-245 (ADR-0017): who the page acts as, what the role may do, and the way to the login page."""
    MODULES = ("session", "api")

    def test_what_each_role_may_do(self):
        out = self.js(r"""
          const r = {};
          const all = () => ['read', 'write', 'admin'].map(s => can(s));
          r.unknown = [all(), signedIn(), webActor()];                      // /me not read yet, or unreadable
          state.me = %(none)s; r.none = [all(), signedIn(), webActor()];
          state.me = %(viewer)s; r.viewer = [all(), signedIn(), webActor() === undefined];
          state.me = %(member)s; r.member = all();
          state.me = %(admin)s; r.admin = all();
          state.me = { principal: null, scope: null, auth: 'session', user: null }; r.noScope = all();
          print(JSON.stringify(r));""" % ME)
        self.assertEqual(out["unknown"], [[True, True, True], False, "web"], "nothing is hidden before the server said who this is")
        self.assertEqual(out["none"], [[True, True, True], False, "web"], "an instance without accounts: as before")
        self.assertEqual(out["viewer"], [[True, False, False], True, True])
        self.assertEqual(out["member"], [True, True, False])
        self.assertEqual(out["admin"], [True, True, True])
        self.assertEqual(out["noScope"], [False, False, False])

    def test_own_changes_and_one_time_passwords(self):
        out = self.js(r"""
          const r = {};
          r.tokenFree = ['web', 'local', 'alice', '', null].map(isOwnActor);
          state.me = %(admin)s;
          r.signedIn = ['web', 'alice', 'bob', 'claude', ''].map(isOwnActor);
          const otp = { principal: 'carol', scope: 'write', auth: 'session', user: { username: 'carol', must_change_password: true } };
          r.must = [mustChangePassword(otp), mustChangePassword(state.me), mustChangePassword(null),
                    mustChangePassword({ auth: 'none', user: null }), mustChangePassword({ auth: 'token', user: otp.user })];
          r.labels = [userLabel(state.me.user), userLabel({ username: 'bob', display_name: '' }), userLabel(null), roleLabel('viewer'), roleLabel('x'), roleLabel(null)];
          print(JSON.stringify(r));""" % ME)
        self.assertEqual(out["tokenFree"], [True, False, False, False, False])
        self.assertEqual(out["signedIn"], [True, True, False, False, False])
        self.assertEqual(out["must"], [True, False, False, False, False])
        self.assertEqual(out["labels"], ["Alice <A>", "bob", "", "Viewer", "x", ""])

    def test_password_rules(self):
        out = self.js(r"""
          const long = 'a long enough one';
          print(JSON.stringify({
            problems: [passwordProblem('', long, long), passwordProblem('old', 'short', 'short'), passwordProblem(long, long, long),
                       passwordProblem('old', long, long + 'x'), passwordProblem('old', long, long),
                       passwordProblem('old', 'ééééééééééé', 'ééééééééééé'), passwordProblem('old', 'éééééééééééé', 'éééééééééééé')],
            ids: PASSWORD_FIELD_IDS, fields: passwordFieldsHtml(), noCurrent: passwordFieldsHtml({ current: false }) }));""")
        fields = [p and p["field"] for p in out["problems"]]
        self.assertEqual(fields, ["current", "next", "next", "again", None, "next", None], "counted in characters, as the server does")
        self.assertIn("at least 12 characters", out["problems"][1]["message"])
        self.assertEqual(out["ids"], {"current": "#pwCurrent", "next": "#pwNew", "again": "#pwAgain"})
        for field, auto in (("pwCurrent", "current-password"), ("pwNew", "new-password"), ("pwAgain", "new-password")):
            self.assertRegex(out["fields"], rf'<label for="{field}">[^<]+</label><input id="{field}"[^>]*type="password"[^>]*autocomplete="{auto}"')
        self.assertIn('aria-describedby="pwHint"', out["fields"])
        self.assertNotIn("pwCurrent", out["noCurrent"])

    def test_account_button_and_menu(self):
        out = self.js(r"""
          const r = { unknown: userButtonHtml() };
          state.me = %(none)s; r.none = userButtonHtml();
          state.me = %(admin)s; r.admin = userButtonHtml(); r.adminMenu = userMenuHtml(state.me);
          state.me = %(member)s; r.member = userButtonHtml(); r.memberMenu = userMenuHtml(state.me);
          state.me = %(viewer)s; r.viewerMenu = userMenuHtml(state.me);
          print(JSON.stringify(r));""" % ME)
        self.assertEqual((out["unknown"], out["none"]), ("", ""), "no account button without accounts")
        self.assertIn('aria-label="Account: Alice &lt;A&gt;"', out["admin"])
        self.assertIn('aria-haspopup="menu" aria-expanded="false" aria-controls="userMenu"', out["admin"])
        self.assertIn('<span class="user-ini" aria-hidden="true">A&lt;</span>', out["admin"])
        self.assertNotIn("<A>", out["admin"] + out["adminMenu"])
        self.assertIn(">B</span>", out["member"])
        self.assertIn("<b>Alice &lt;A&gt;</b><span>alice · Admin</span>", out["adminMenu"])
        for menu in (out["adminMenu"], out["memberMenu"], out["viewerMenu"]):
            self.assertIn('role="menuitem" id="umPassword"', menu)
            self.assertIn('role="menuitem" id="umSignOut"', menu)
        self.assertIn("<span>bob · Member</span>", out["memberMenu"])
        # TKT-246: everyone manages their own tokens; users and all tokens are an admin's
        ids = lambda menu: re.findall(r'role="menuitem" id="(\w+)"', menu)
        self.assertEqual(ids(out["adminMenu"]), ["umTokens", "umUsers", "umAllTokens", "umPassword", "umSignOut"])
        self.assertEqual(ids(out["memberMenu"]), ["umTokens", "umPassword", "umSignOut"])
        self.assertEqual(ids(out["viewerMenu"]), ["umTokens", "umPassword", "umSignOut"])

    def test_the_way_to_the_login_page_carries_only_a_project_key(self):
        out = self.js(r"""
          const hashes = ['#DEMO', '#TKT-2', '', null, '#', '#//evil.example', '#/\\evil.example', '#DEMO?next=https://evil.example',
                          '#javascript:alert(1)', '#' + 'A'.repeat(41), '#a b', 'DEMO', '#%2F%2Fevil.example'];
          print(JSON.stringify({ safe: hashes.map(safeHash), login: [loginUrl('#DEMO'), loginUrl('#//evil.example'), loginUrl()],
                                 board: [boardUrl('#DEMO'), boardUrl('#//evil.example'), boardUrl('')] }));""")
        self.assertEqual(out["safe"], ["#DEMO", "#TKT-2"] + [""] * 11)
        self.assertEqual(out["login"], ["/static/login.html#DEMO", "/static/login.html", "/static/login.html"])
        self.assertEqual(out["board"], ["/#DEMO", "/", "/"], "always a path on this origin")

    def test_a_401_goes_to_the_login_page_once(self):
        """js/api.js: 401 (no session, an ended one, a disabled user) sends the board to the login page, keeping the
        open project. Other failures don't, and on the login page itself a 401 is just the answer."""
        out = self.js(ApiTests.FAKE + r"""
          const went = [];
          location = { hash: '#DEMO', replace: url => went.push(url) };
          const no = code => ({ error: { code, message: code, request_id: 'r' } });
          routes['/api/v1/projects'] = [401, no('unauthenticated')];
          routes['/api/v1/tickets/DEMO-1'] = [403, no('insufficient_scope')];
          routes['/api/v1/meta'] = [503, no('unavailable')];
          const tryIt = async (m, p) => { try { await api(m, p, m === 'GET' ? undefined : {}); return 'ok'; } catch (e) { return [e.status, e.code, e instanceof ApiFailure]; } };
          (async () => {
            const r = {};
            r.forbidden = await tryIt('PATCH', '/tickets/DEMO-1'); r.down = await tryIt('GET', '/meta'); r.before = went.slice();
            r.first = await tryIt('GET', '/projects'); r.second = await tryIt('GET', '/projects'); r.went = went.slice(); r.leaving = state.leaving;
            state.leaving = false; state.onLoginPage = true; went.length = 0;
            r.onLogin = await tryIt('GET', '/projects'); r.wentOnLogin = went.slice();
            return r;
          })().then(r => print(JSON.stringify(r)));""")
        self.assertEqual(out["forbidden"], [403, "insufficient_scope", True])
        self.assertEqual(out["down"], [503, "unavailable", True])
        self.assertEqual(out["before"], [], "only a 401 leaves the page")
        self.assertEqual(out["first"], [401, "unauthenticated", True], "the caller still gets the failure")
        self.assertEqual(out["went"], ["/static/login.html#DEMO"], "once, however many requests fail")
        self.assertTrue(out["leaving"])
        self.assertEqual((out["onLogin"], out["wentOnLogin"]), ([401, "unauthenticated", True], []))

    def test_load_me_and_the_exposed_banner(self):
        out = self.js(ApiTests.FAKE + r"""
          routes['/api/v1/me'] = [200, %(viewer)s];
          const h = { ok: true, exposed: true, backups: { warnings: [] } };
          (async () => {
            const r = { before: healthBanner(h) };
            const me = await loadMe();
            r.me = [me.principal, state.me === me, calls]; r.after = healthBanner(h);
            state.me = %(none)s; r.none = healthBanner(h);
            return r;
          })().then(r => print(JSON.stringify(r)));""" % ME)
        self.assertEqual(out["me"], ["vera", True, [["/api/v1/me", "GET", None]]])
        self.assertIn("This board has no login", out["before"])
        self.assertIn("This board has no login", out["none"], "token-free and exposed: the warning stays")
        self.assertEqual(out["after"], "", "signed in: there is a login, so the warning would be false")


class AccountsTests(UiLogicTestCase):
    """TKT-246 (ADR-0017 §7, §8): users and tokens in the web app (js/accounts.js). The server decides everything;
    these are the page's own rules: what each role is offered, one-time passwords, the last admin, and that a
    secret is shown once and kept nowhere."""
    MODULES = ("accounts", "session", "api", "dialog")
    USERS = r"""
      const U = (username, role, extra = {}) => ({ username, display_name: '', role, disabled: false, disabled_at: null,
        must_change_password: false, created_at: '2026-12-01T10:00:00Z', password_changed_at: null, ...extra });
      const TK = (id, name, extra = {}) => ({ id, name, scope: 'write', user: null, created_by: { principal: 'alice', agent: null },
        created_at: '2026-12-01T10:00:00Z', expires_at: null, revoked_at: null, last_used_at: null, ...extra });
      const NOW = Date.parse('2026-12-28T12:00:00Z');
    """
    # A stand-in for the page's dialog: every element asked for exists, and remembers what was done to it.
    DOM = r"""
      const store = {};
      const put = (name, value) => Object.defineProperty(globalThis, name, { value, writable: true, configurable: true });
      put('sessionStorage', { getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { store[k] = String(v); }, removeItem: k => { delete store[k]; } });
      const fakeDlg = () => {
        const els = {}, on = {}, d = { open: false, html: [], focused: null, els, on, className: '',
          set innerHTML(h) { d.html.push(h); for (const k of Object.keys(els)) delete els[k]; },
          get innerHTML() { return d.html[d.html.length - 1] || ''; },
          querySelector(sel) {
            if (!els[sel]) els[sel] = { sel, textContent: '', value: '', checked: true, disabled: false, dataset: {}, focus() { d.focused = sel; } };
            return els[sel]; },
          querySelectorAll: () => [],
          addEventListener(t, f) { (on[t] ||= []).push(f); },
          removeEventListener(t, f) { on[t] = (on[t] || []).filter(x => x !== f); },
          showModal() { d.open = true; },
          close() { d.open = false; (on.close || []).slice().forEach(f => f()); } };
        return d;
      };
      const dlg = fakeDlg();
      document = { querySelector: sel => (sel === '#dlg' ? dlg : dlg.querySelector(sel)) };
      put('FormData', class { constructor(form) { this.form = form; } *[Symbol.iterator]() { yield* Object.entries(this.form.fields); } });
      const tick = () => new Promise(r => Promise.resolve().then(() => Promise.resolve()).then(r));
      const settle = async () => { for (let i = 0; i < 30; i++) await tick(); };
    """

    def test_scopes_and_expiry_by_role(self):
        out = self.js(r"""
          const day = 86400000, now = Date.parse('2026-12-28T12:00:00.123Z');
          print(JSON.stringify({
            scopes: ['viewer', 'member', 'admin', 'owner', null].map(scopeOptions),
            defaults: ['viewer', 'member', 'admin'].map(defaultScope),
            expiry: [expiryOptions(false), expiryOptions(true)], dflt: EXPIRY_DEFAULT,
            at: ['30', '90', '365', 'never', 'bogus'].map(c => expiresAt(c, now)),
            offered: [false, true].map(admin => expiryOptions(admin).map(c => expiresAt(c, now))
              .map(at => at === null ? null : (Date.parse(at) - now) / day)),
            forms: { viewer: tokenFormHtml({ role: 'viewer', admin: false }), member: tokenFormHtml({ role: 'member', admin: false }),
                     admin: tokenFormHtml({ role: 'admin', admin: true }), service: tokenFormHtml({ role: null, admin: true }),
                     kept: tokenFormHtml({ role: 'member', admin: false, fields: { name: 'ci <1>', scope: 'admin', expiry: 'never' } }) } }));""")
        self.assertEqual(out["scopes"], [["read"], ["read", "write"], ["read", "write", "admin"], [], []],
                         "never above the role; an unknown role is offered nothing")
        self.assertEqual(out["defaults"], ["read", "write", "write"])
        self.assertEqual(out["expiry"], [["30", "90", "365"], ["30", "90", "365", "never"]], "'never' is an admin's")
        self.assertEqual(out["dflt"], "365")
        self.assertEqual(out["at"], ["2027-01-27T12:00:00Z", "2027-03-28T12:00:00Z", "2027-12-28T12:00:00Z", None,
                                     "2027-12-28T12:00:00Z"], "whole seconds, as the API's pattern; an unknown choice is the default")
        # TKT-318: the server refuses a member's or viewer's own token with no expiry or one more than 366 days ahead
        member, admin = out["offered"]
        self.assertEqual(len(member), 3)
        self.assertTrue(all(d is not None and 0 < d <= 366 for d in member), member)
        self.assertEqual(admin[-1], None, "only an admin is offered a token that never expires")
        values = lambda html, field: re.findall(r'<option value="(\w+)"', re.search(rf'id="{field}".*?</select>', html, re.S).group(0))
        chosen = lambda html, field: re.findall(r'<option value="(\w+)" selected', re.search(rf'id="{field}".*?</select>', html, re.S).group(0))
        forms = out["forms"]
        self.assertEqual([values(forms[k], "tkScope") for k in ("viewer", "member", "admin", "service")],
                         [["read"], ["read", "write"], ["read", "write", "admin"], ["read", "write", "admin"]])
        self.assertEqual([values(forms[k], "tkExpiry")[-1] for k in ("viewer", "member", "admin", "service")],
                         ["365", "365", "never", "never"])
        self.assertEqual([chosen(forms[k], "tkExpiry") for k in ("viewer", "admin")], [["365"], ["365"]], "one year by default")
        hint = '<p class="field-hint" id="tkExpiryHint">A token of a member or viewer lasts at most one year.'
        self.assertEqual([hint in forms[k] for k in ("viewer", "member", "admin", "service")], [True, True, False, False])
        self.assertIn('name="expiry" aria-describedby="tkExpiryHint"', forms["member"])
        self.assertNotIn("tkExpiryHint", forms["admin"])
        self.assertEqual((chosen(forms["kept"], "tkScope"), chosen(forms["kept"], "tkExpiry")), (["write"], ["365"]),
                         "a kept draft can't choose what the role isn't offered")
        self.assertIn('value="ci &lt;1&gt;"', forms["kept"])
        self.assertIn("Not a username", forms["service"])
        for html in forms.values():
            for field in ("tkName", "tkScope", "tkExpiry"):
                self.assertIn(f'<label for="{field}">', html)

    def test_generated_one_time_password(self):
        out = self.js(r"""
          const counter = start => bytes => { for (let i = 0; i < bytes.length; i++) bytes[i] = (start + i) % 256; };
          const seen = new Set();
          let seed = 1;
          const lcg = bytes => { for (let i = 0; i < bytes.length; i++) { seed = (seed * 1103515245 + 12345) >>> 0; bytes[i] = seed >>> 24; } };
          const many = Array.from({ length: 300 }, () => generatePassword(lcg));
          many.forEach(p => [...p].forEach(c => seen.add(c)));
          const fills = [];
          Object.defineProperty(globalThis, 'crypto', { configurable: true, writable: true,
            value: { getRandomValues: bytes => { fills.push(bytes.length); bytes.fill(7); return bytes; } } });
          const real = generatePassword();
          print(JSON.stringify({ alphabet: OTP_ALPHABET, length: OTP_LENGTH, min: PASSWORD_MIN,
            fromZero: generatePassword(counter(0)), rejected: generatePassword(counter(200)),
            lengths: [...new Set(many.map(p => p.length))], distinct: new Set(many).size, seen: [...seen].sort().join(''),
            real, fills, field: otpFieldHtml(),
            problems: [passwordFieldProblem(''), passwordFieldProblem('short'), passwordFieldProblem(real)].map(p => p && p.field) }));""")
        alphabet = out["alphabet"]
        self.assertEqual(len(alphabet), len(set(alphabet)))
        self.assertEqual(len(alphabet), 54)
        self.assertRegex(alphabet, r"^[A-Za-z0-9]+$")
        for c in "0Oo1IlLi":
            self.assertNotIn(c, alphabet, "characters that are mistaken for each other")
        self.assertEqual(out["length"], 16)
        self.assertGreaterEqual(out["length"], out["min"], "long enough for the server")
        self.assertEqual(out["fromZero"], alphabet[:16], "byte b is symbol b mod 54")
        # bytes 216..255 are past the last whole multiple of 54 and are thrown away: 200..215 -> 38..53, then 0..
        self.assertEqual(out["rejected"], alphabet[38:54], "no modulo bias: the top 40 byte values are not used")
        self.assertEqual(out["lengths"], [16])
        self.assertEqual(out["distinct"], 300)
        self.assertEqual(out["seen"], "".join(sorted(alphabet)), "every symbol comes up")
        self.assertEqual(out["real"], alphabet[7] * 16, "the page draws from crypto.getRandomValues")
        self.assertEqual(out["fills"], [32])
        self.assertEqual(out["problems"], ["password", "password", None])
        self.assertIn('autocomplete="off"', out["field"])
        self.assertIn("can’t be switched off", out["field"], "an admin-made password is always one-time")
        self.assertNotIn("checkbox", out["field"])

    def test_users_list_and_the_last_admin(self):
        out = self.js(self.USERS + r"""
          const one = [U('alice', 'admin', { display_name: 'Alice <A>' }), U('bob', 'member', { must_change_password: true }),
                       U('dora', 'admin', { disabled: true, disabled_at: '2026-12-02T10:00:00Z' }), U('vera', 'viewer')];
          const two = [U('alice', 'admin'), U('carl', 'admin')];
          const tokens = [TK(1, 'a', { user: 'bob' }), TK(2, 'b', { user: 'bob' }), TK(3, 'gone', { user: 'bob', revoked_at: '2026-12-02T10:00:00Z' }),
                          TK(4, 'old', { user: 'vera', expires_at: '2026-12-28T11:59:59Z' }), TK(5, 'svc')];
          const counts = tokenCounts(tokens, NOW);
          print(JSON.stringify({ sole: [soleAdmin(one), soleAdmin(two), soleAdmin([]), soleAdmin([U('x', 'member')])], counts,
            status: one.map(userStatus), hint: SOLE_ADMIN_HINT,
            one: usersHtml(one, counts, 'alice'), two: usersHtml(two, null, 'alice'),
            failure: failureText(new ApiFailure("'alice' is the last active admin and can't be disabled; make another user an admin first", 409, 'conflict')),
            noText: failureText(new Error('')),
            problems: [{ username: 'ok.name-1', password: 'x'.repeat(12) }, { username: '', password: 'x'.repeat(12) }, { username: '-bad', password: 'x'.repeat(12) },
                       { username: 'a b', password: 'x'.repeat(12) }, { username: 'ok', password: 'short' }].map(f => userProblem(f)?.field ?? null) }));""")
        self.assertEqual(out["sole"], ["alice", None, None, None], "a disabled admin doesn't count")
        self.assertEqual(out["counts"], {"bob": 2}, "live tokens of users only")
        self.assertEqual(out["status"], ["Active", "Must change password", "Disabled", "Active"])
        row = lambda html, name: re.search(rf'<li class="acct-row[^"]*" data-user="{name}">.*?</li>', html, re.S).group(0)
        alice = row(out["one"], "alice")
        self.assertIn("<b>Alice &lt;A&gt;</b>", alice)
        self.assertNotIn("<A>", out["one"])
        self.assertIn('<select data-act="role" aria-label="Role of alice" disabled aria-describedby="sole-alice">', alice)
        self.assertIn('data-act="disable" disabled aria-describedby="sole-alice">', alice)
        self.assertIn(f'<p class="field-hint" id="sole-alice">{out["hint"]}</p>', alice, "the reason is on the page, not a dead control")
        self.assertIn("The only admin.", out["hint"])
        self.assertNotIn('data-act="reset"', alice, "your own password: Change password in the menu")
        self.assertNotIn('data-act="signout"', alice)
        self.assertIn('<span class="wf-tag">You</span>', alice)
        bob = row(out["one"], "bob")
        self.assertIn("bob · Member · 2 tokens", bob)
        self.assertIn("Must change password", bob)
        for act in ("reset", "signout", "disable"):
            self.assertIn(f'data-act="{act}"', bob)
        self.assertNotIn("disabled", bob)
        self.assertRegex(bob, r'<option value="member" selected>Member</option>')
        dora = row(out["one"], "dora")
        self.assertIn('class="acct-row off"', dora)
        self.assertIn('data-act="enable"', dora)
        self.assertNotIn('data-act="disable"', dora)
        self.assertIn("vera · Viewer · 0 tokens", row(out["one"], "vera"))
        self.assertNotIn("delete", out["one"].lower(), "users are disabled, never deleted")
        self.assertNotIn("disabled", out["two"], "two admins: either may be changed")
        self.assertNotIn("token", row(out["two"], "carl"), "no counts when the tokens could not be read")
        self.assertEqual(out["failure"], "'alice' is the last active admin and can't be disabled; make another user an admin first.",
                         "the server's own sentence for a 409")
        self.assertEqual(out["noText"], "The request failed.")
        self.assertEqual(out["problems"], [None, "username", "username", "username", "password"])

    def test_taking_your_own_admin_role_away_asks_first(self):
        """Architect's review of TKT-246: an admin who picks a lower role for themselves is asked in their own row;
        "Keep admin" puts the select back. Other users' roles, and admin -> admin, change at once."""
        out = self.js(self.USERS + r"""
          const el = sel => ({ sel, onclick: null, focused: 0, focus() { this.focused++; } });
          const box = () => { const kids = {}, b = { hidden: true, innerHTML: '', kids, querySelector: sel => (kids[sel] ||= el(sel)) }; return b; };
          const r = { needs: [ownRoleNeedsConfirm('alice', 'alice', 'member'), ownRoleNeedsConfirm('alice', 'alice', 'viewer'),
                              ownRoleNeedsConfirm('alice', 'alice', 'admin'), ownRoleNeedsConfirm('bob', 'alice', 'viewer'),
                              ownRoleNeedsConfirm('bob', undefined, 'viewer')],
                      html: ownRoleConfirmHtml('member'),
                      rows: usersHtml([U('alice', 'admin'), U('carl', 'admin')], null, 'alice') };
          let applied = 0;
          const a = box(), sa = { value: 'member', focused: 0, focus() { this.focused++; } };
          askOwnRole(a, sa, 'admin', () => applied++);
          r.asked = [a.hidden, a.innerHTML.includes('Make yourself member?'), a.kids['[data-own="no"]'].focused, applied];
          a.kids['[data-own="no"]'].onclick();
          r.kept = [sa.value, a.hidden, a.innerHTML, sa.focused, applied];
          const b = box(), sb = { value: 'viewer', focus() {} };
          askOwnRole(b, sb, 'admin', () => applied++);
          b.kids['[data-own="yes"]'].onclick();
          r.changed = [sb.value, b.hidden, applied];
          print(JSON.stringify(r));""")
        self.assertEqual(out["needs"], [True, True, False, False, False])
        self.assertIn("Make yourself member?", out["html"])
        self.assertIn("only another admin can make you an admin again", out["html"])
        self.assertLess(out["html"].index('data-own="no"'), out["html"].index('data-own="yes"'), "Keep admin comes first")
        self.assertEqual(out["rows"].count("data-own-confirm"), 1, "only your own row can ask")
        self.assertRegex(out["rows"], r'(?s)data-user="alice">.*data-own-confirm role="alert" hidden></div>\s*</li>.*data-user="carl"')
        self.assertEqual(out["asked"], [False, True, 1, 0], "the question shows, focus on Keep admin, nothing sent yet")
        self.assertEqual(out["kept"], ["admin", True, "", 1, 0], "declined: the select is back on the old role and nothing was sent")
        self.assertEqual(out["changed"], ["viewer", True, 1])
        src = (JS_DIR / "accounts.js").read_text()
        self.assertIn("if (ownRoleNeedsConfirm(name, me, s.value)) askOwnRole($('[data-own-confirm]', row), s, was, apply); else apply();", src)
        self.assertNotIn("confirm(", src.replace("confirmed(", ""), "the page's own question, not the browser's")

    def test_token_lists(self):
        out = self.js(self.USERS + r"""
          const tokens = [TK(1, 'laptop <1>', { user: 'bob', last_used_at: '2026-12-20T10:00:00Z', expires_at: '2027-01-01T00:00:00Z' }),
                          TK(2, 'ci', { scope: 'read' }), TK(3, 'gone', { user: 'bob', revoked_at: '2026-12-02T10:00:00Z' }),
                          TK(4, 'old', { user: 'vera', expires_at: '2026-12-28T12:00:00Z' })];
          print(JSON.stringify({ live: tokens.map(t => isLive(t, NOW)), mine: tokensHtml(tokens.filter(t => t.user === 'bob'), { now: NOW }),
            all: tokensHtml(tokens, { owner: true, now: NOW }), none: tokensHtml([], { empty: 'You have no tokens.' }),
            onlyGone: tokensHtml([tokens[2]], { now: NOW }) }));""")
        self.assertEqual(out["live"], [True, True, False, False], "expired at this very second is expired")
        self.assertIn("<b>laptop &lt;1&gt;</b>", out["mine"])
        self.assertNotIn("<1>", out["mine"])
        self.assertNotIn("Service token", out["mine"])
        self.assertNotIn("User bob", out["mine"], "your own list has no owner column")
        self.assertEqual(out["mine"].count('data-act="revoke"'), 1, "a revoked token can't be revoked again")
        self.assertIn("Revoked or expired (1)", out["mine"])
        self.assertIn("Last used", out["mine"])
        self.assertIn("Expires", out["mine"])
        self.assertIn('<span class="wf-tag">User bob</span>', out["all"])
        self.assertIn('<span class="wf-tag">Service token</span>', out["all"])
        self.assertIn("Never used", out["all"])
        self.assertIn("Never expires", out["all"])
        self.assertIn("Revoked or expired (2)", out["all"])
        self.assertEqual(out["all"].count('data-act="revoke"'), 2)
        self.assertIn('<p class="acct-empty">You have no tokens.</p>', out["none"])
        self.assertIn("No tokens yet.", out["onlyGone"])
        self.assertNotIn("secret", out["all"].lower())

    def test_secret_panel_shows_once_and_clears(self):
        out = self.js(self.DOM + r"""
          const SECRET = 'lesto_SECRETSECRETSECRET';
          const r = {};
          const holder = { value: SECRET };
          let done = 0;
          showSecret({ kind: 'token', title: 'Token <ci> is created', lead: 'Copy it now.' }, holder, () => { done++; });
          const shown = dlg.querySelector('#secretValue');
          r.shown = shown.textContent === SECRET; r.html = dlg.innerHTML; r.open = dlg.open; r.focus = dlg.focused;
          r.inHtml = dlg.html.some(h => h.includes(SECRET)); r.title = document.title === undefined || !String(document.title).includes(SECRET);
          dlg.close();                                                    // Escape or the backdrop, after the question
          r.closed = [shown.textContent, holder.value, done, (dlg.on.close || []).length];
          const again = { value: SECRET };
          showSecret({ kind: 'password', title: 'bob is added', lead: 'Give it.' }, again, () => { done++; });
          const pw = dlg.querySelector('#secretValue');
          r.pwHtml = dlg.innerHTML;
          dlg.querySelector('#secretForm').onsubmit({ preventDefault() {} });   // Done
          r.done = [pw.textContent, again.value, done, (dlg.on.close || []).length];
          // Escape showed the question (dialog.js unhides the box): keep it open, or close for good
          const third = { value: SECRET };
          showSecret({ kind: 'token', title: 't', lead: 'l' }, third, () => { done++; });
          const ask = dlg.querySelector('[data-close-ask]'), v3 = dlg.querySelector('#secretValue');
          ask.hidden = false; dlg.querySelector('[data-close-keep]').onclick();
          r.keep = [ask.hidden, dlg.open, v3.textContent === SECRET, dlg.focused];
          dlg.querySelector('#secretClose').onclick();
          r.closeAnyway = [dlg.open, v3.textContent, third.value, done];
          r.stored = JSON.stringify(store);
          const loose = { value: 'x' }; clearSecret(null, loose); r.loose = loose.value;
          print(JSON.stringify(r));""")
        self.assertTrue(out["shown"], "the secret is put in as text")
        self.assertFalse(out["inHtml"], "and never written as HTML")
        self.assertTrue(out["open"])
        self.assertEqual(out["focus"], "#secretCopy", "not Done: a stray Enter must not close the panel")
        self.assertEqual(out["closed"], ["", "", 0, 0], "closing takes it out of the element and the memory; nothing is drawn after a close")
        self.assertEqual(out["done"], ["", "", 1, 0], "Done clears, then draws the list")
        self.assertEqual(out["stored"], "{}", "nothing in storage")
        self.assertEqual(out["loose"], "")
        html = out["html"]
        self.assertEqual(out["keep"], [True, True, True, "#secretCopy"], "Keep it open: the question goes, the secret stays")
        self.assertEqual(out["closeAnyway"], [False, "", "", 1], "Close without copying: closed and cleared, no list drawn")
        self.assertIn('<form id="secretForm" data-close-guard>', html)
        self.assertRegex(html, r'<div class="acct-confirm" data-close-ask role="alert" hidden><p>Close this\? The token is not shown again\.</p>')
        self.assertLess(html.index("data-close-keep"), html.index('id="secretClose"'), "the safe answer comes first")
        self.assertIn("Token &lt;ci&gt; is created", html)
        self.assertIn("<code>LESTO_TOKEN_FILE</code>", html)
        self.assertIn("umask 077", html)
        self.assertIn('role="status"', html)
        self.assertIn("Close this? The one-time password is not shown again.", out["pwHtml"])
        self.assertNotIn("LESTO_TOKEN_FILE", out["pwHtml"])

    def test_a_guarded_dialog_asks_in_the_page_before_closing(self):
        """dialog.js: Escape and the backdrop don't close a guarded dialog. They show its own question (QA on
        TKT-246: never a browser confirm(), which blocks the page) with focus on the safe answer."""
        out = self.js(DialogWiringTests.FAKE + r"""
          const d = fakeDialog();
          const box = { hidden: true }, keep = { focused: 0, focus() { this.focused++; } };
          d.querySelector = sel => ({ '[data-close-guard]': {}, '[data-close-ask]': box, '[data-close-keep]': keep })[sel] || null;
          const r = { escapeKept: d.escape(), afterEscape: [box.hidden, keep.focused] };
          box.hidden = true; d.tap(20, 20); r.afterTap = [d.open, box.hidden, keep.focused];
          r.may = d.ctl.mayClose(); r.closed = d.closed; r.asked = d.asked;
          d.type(field('INPUT')); r.typedToo = [d.escape(), d.asked.length];
          d.close(); r.ownButton = d.closed;                       // the panel's own buttons still close it
          const e = fakeDialog(); e.querySelector = () => null; e.tap(20, 20); r.plain = [e.closed, e.asked];
          const g = fakeDialog(); g.querySelector = sel => (sel === '[data-close-guard]' ? {} : null); r.noBox = [g.escape(), g.asked];
          print(JSON.stringify(r));""", ("dialog",))
        self.assertEqual((out["escapeKept"], out["afterEscape"]), (True, [False, 1]), "Escape: stays open, the question shows")
        self.assertEqual(out["afterTap"], [True, False, 2], "the backdrop: the same")
        self.assertEqual((out["may"], out["closed"], out["asked"]), (False, 0, []), "the browser's confirm is never used")
        self.assertEqual(out["typedToo"], [True, 0])
        self.assertEqual(out["ownButton"], 1)
        self.assertEqual(out["plain"], [1, []], "a dialog without a guard closes as before")
        self.assertEqual(out["noBox"], [True, []], "a guard without a question box still keeps the dialog open")

    def test_menu_entries_give_focus_back_to_the_account_button(self):
        """QA on TKT-246: after Escape on a dialog opened from the account menu, focus was on <body>. The menu
        entry now refocuses the button that opened the menu before the dialog opens, so the browser's own
        return-focus-on-close lands there. Change password (TKT-245) goes the same way."""
        src = (JS_DIR / "session.js").read_text()
        self.assertIn("$('#umPassword', menu).onclick = () => { closeUserMenu(true); passwordDialog(); };", src)
        self.assertIn("if (item) item.onclick = () => { closeUserMenu(true); open(); };", src)
        out = self.js(r"""
          const btn = id => ({ id, attrs: { 'aria-expanded': 'false' }, focused: 0, getAttribute(k) { return this.attrs[k]; },
                               setAttribute(k, v) { this.attrs[k] = v; }, focus() { this.focused++; } });
          const side = btn('userBtn'), top = btn('userBtnTop'), menu = { hidden: false };
          document = { querySelector: sel => ({ '#userBtn': side, '#userBtnTop': top, '#userMenu': menu })[sel] || null };
          top.attrs['aria-expanded'] = 'true';
          const r = { closed: closeUserMenu(true), focus: [side.focused, top.focused], hidden: menu.hidden, expanded: top.attrs['aria-expanded'] };
          r.again = closeUserMenu(true); r.focusAfter = [side.focused, top.focused];
          print(JSON.stringify(r));""", ("session",))
        self.assertEqual(out, {"closed": True, "focus": [0, 1], "hidden": True, "expanded": "false", "again": False, "focusAfter": [0, 1]})

    def test_a_form_keeps_its_text_over_a_401_but_never_a_password(self):
        out = self.js(ApiTests.FAKE + self.DOM + r"""
          state.me = %(admin)s;
          const went = [];
          location = { hash: '#DEMO', replace: url => went.push(url) };
          const f = { username: 'carol', display_name: 'Carol C', role: 'member', password: 'PASSWORDPASSWORD', secret: 'S3CRET', extra: 'x' };
          const no = (code, message) => ({ error: { code, message, request_id: 'r' } });
          const el = () => ({ textContent: '', disabled: false });
          (async () => {
            const r = {};
            r.draft = draftOf('user', f, 1000); r.tokenDraft = draftOf('token', { name: 'ci', scope: 'write', expiry: '90', secret: 'S3CRET' }, 1000);
            // 401: the page leaves for the login page, the draft waits
            routes['/api/v1/users'] = [401, no('unauthenticated', 'sign in')];
            let err = el(), go = el();
            r.lost = (await submit(draftOf('user', f), () => api('POST', '/users', f), err, go)) === undefined;
            r.after401 = [went.slice(), err.textContent, store[DRAFT_KEY] !== undefined, JSON.stringify(store).includes('PASSWORD'), JSON.stringify(store).includes('S3CRET')];
            const now = JSON.parse(store[DRAFT_KEY]).at;
            r.back = takeDraft(now + 60000); r.once = takeDraft(now + 60000);
            // someone else signs in, or it is too old, or it is not ours
            saveDraft(draftOf('user', f, 1000)); state.me = %(member)s; r.other = takeDraft(2000); state.me = %(admin)s;
            saveDraft(draftOf('user', f, 1000)); r.old = takeDraft(1000 + DRAFT_MAX_AGE_MS + 1); r.oldGone = store[DRAFT_KEY] === undefined;
            store[DRAFT_KEY] = 'not json'; r.junk = takeDraft(2000);
            store[DRAFT_KEY] = JSON.stringify({ kind: 'constructor', who: 'alice', at: 1000, fields: {} }); r.badKind = takeDraft(2000);
            store[DRAFT_KEY] = JSON.stringify({ kind: 'user', who: 'alice', at: 1000, fields: { username: 'eve', password: 'planted', role: 7 } });
            r.planted = takeDraft(2000);
            // any other failure: the text is still in the form, so nothing waits; the server's words show
            state.leaving = false;
            routes['/api/v1/users'] = [409, no('already_exists', "a user 'carol' already exists")];
            err = el(); go = el();
            r.conflict = [await submit(draftOf('user', f), () => api('POST', '/users', f), err, go), err.textContent, go.disabled, store[DRAFT_KEY] === undefined];
            routes['/api/v1/users'] = [201, { username: 'carol' }];
            err = el(); go = el();
            r.made = [await submit(draftOf('user', f), () => api('POST', '/users', f), err, go), err.textContent, go.disabled, store[DRAFT_KEY] === undefined];
            routes['/api/v1/me/sessions'] = [204, undefined];
            r.noBody = await submit(null, () => api('DELETE', '/me/sessions'), el(), el());
            return r;
          })().then(r => print(JSON.stringify(r)));""" % ME)
        self.assertEqual(out["draft"], {"kind": "user", "who": "alice", "at": 1000,
                                        "fields": {"username": "carol", "display_name": "Carol C", "role": "member"}})
        self.assertEqual(out["tokenDraft"]["fields"], {"name": "ci", "scope": "write", "expiry": "90"})
        self.assertTrue(out["lost"], "no answer: the caller stops")
        self.assertEqual(out["after401"], [["/static/login.html#DEMO"], "", True, False, False],
                         "the draft waits in this tab; no password, no secret")
        self.assertEqual(out["back"]["fields"], {"username": "carol", "display_name": "Carol C", "role": "member"})
        self.assertIsNone(out["once"], "read once")
        self.assertEqual((out["other"], out["old"], out["oldGone"], out["junk"], out["badKind"]), (None, None, True, None, None))
        self.assertEqual(out["planted"]["fields"], {"username": "eve"}, "only the named text fields come back, whatever is in storage")
        self.assertEqual(out["conflict"], [None, "A user 'carol' already exists.", False, True])
        self.assertEqual(out["made"], [{"username": "carol"}, "", True, True])
        self.assertIsNone(out["noBody"], "a 204 is a success, not a failure")

    def test_creating_a_token_end_to_end(self):
        """New token: the request, the one-time panel, and back to the list. The secret is in the panel's element
        only: not in any HTML written, not in storage."""
        out = self.js(ApiTests.FAKE + self.USERS + self.DOM + r"""
          state.me = %(member)s;
          const SECRET = 'lesto_abcDEF123';
          routes['/api/v1/me/tokens'] = [201, { ...TK(9, 'laptop', { user: 'bob' }), secret: SECRET }];
          routes['/api/v1/me/tokens?limit=200'] = [200, { items: [TK(9, 'laptop', { user: 'bob' })], next_cursor: null }];
          (async () => {
            const r = {};
            newTokenDialog(false);
            r.form = dlg.innerHTML; r.focus = dlg.focused;
            const form = dlg.querySelector('#tokenForm');
            await form.onsubmit({ preventDefault() {}, target: { fields: { name: '  ', scope: 'write', expiry: '90' } } });
            r.empty = [dlg.querySelector('#formErr').textContent, calls.length, dlg.focused];
            const before = Date.now();
            await form.onsubmit({ preventDefault() {}, target: { fields: { name: ' laptop ', scope: 'write', expiry: '90' } } });
            const sent = calls[0];
            r.sent = [sent[0], sent[1], sent[2].name, sent[2].scope, Object.keys(sent[2]).sort()];
            r.days = Math.round((Date.parse(sent[2].expires_at) - before) / 86400000);
            r.panel = dlg.innerHTML; r.shown = dlg.querySelector('#secretValue').textContent === SECRET;
            const value = dlg.querySelector('#secretValue');
            dlg.querySelector('#secretForm').onsubmit({ preventDefault() {} });
            await settle();
            r.cleared = value.textContent; r.list = dlg.innerHTML; r.calls = calls.map(c => [c[0], c[1]]);
            r.leaks = [dlg.html.some(h => h.includes(SECRET)), JSON.stringify(store).includes(SECRET), Object.keys(store)];
            // TKT-318: "never" is not a member's choice. A form that submits it anyway sends nothing and says why.
            calls.length = 0;
            newTokenDialog(false);
            await dlg.querySelector('#tokenForm').onsubmit({ preventDefault() {}, target: { fields: { name: 'forever', scope: 'write', expiry: 'never' } } });
            r.never = [dlg.querySelector('#formErr').textContent, calls.length, dlg.focused];
            // an admin whose session still says admin but whose role is not (demoted meanwhile): the role decides
            state.me = { ...%(admin)s, user: { username: 'alice', display_name: '', role: 'member', must_change_password: false } };
            newTokenDialog(false);
            r.demotedForm = dlg.innerHTML;
            await dlg.querySelector('#tokenForm').onsubmit({ preventDefault() {}, target: { fields: { name: 'forever', scope: 'write', expiry: 'never' } } });
            r.demoted = [dlg.querySelector('#formErr').textContent, calls.length];
            // an admin's own token may never expire: null goes to POST /me/tokens
            state.me = %(admin)s;
            newTokenDialog(false);
            r.adminForm = dlg.innerHTML;
            await dlg.querySelector('#tokenForm').onsubmit({ preventDefault() {}, target: { fields: { name: 'mine', scope: 'admin', expiry: 'never' } } });
            r.adminSent = calls[0]; calls.length = 0;
            // a viewer is offered read only; an admin's service token goes to POST /tokens
            state.me = %(admin)s; calls.length = 0;
            routes['/api/v1/tokens'] = [201, { ...TK(10, 'codex'), secret: SECRET }];
            newTokenDialog(true);
            r.service = dlg.innerHTML;
            await dlg.querySelector('#tokenForm').onsubmit({ preventDefault() {}, target: { fields: { name: 'codex', scope: 'write', expiry: 'never' } } });
            r.serviceSent = calls[0];
            dlg.close();
            return r;
          })().then(r => print(JSON.stringify(r)));""" % ME)
        self.assertIn("New token", out["form"])
        self.assertEqual(out["focus"], "#tkName")
        self.assertEqual(out["empty"], ["Give the token a name.", 0, "#tkName"])
        self.assertEqual(out["sent"], ["/api/v1/me/tokens", "POST", "laptop", "write", ["expires_at", "name", "scope"]],
                         "no actor: the token is the signed-in user's")
        self.assertEqual(out["days"], 90)
        self.assertIn("Token laptop is created", out["panel"])
        self.assertTrue(out["shown"])
        self.assertEqual(out["cleared"], "")
        self.assertIn("Token laptop is created.", out["list"])
        self.assertIn('data-token="9"', out["list"])
        self.assertIn('id="signOutOthers"', out["list"], "sign out other devices sits with your tokens")
        self.assertEqual(out["calls"], [["/api/v1/me/tokens", "POST"], ["/api/v1/me/tokens?limit=200", "GET"]])
        self.assertEqual(out["leaks"], [False, False, []], "never HTML, never storage; the draft is dropped on success")
        refused = "Choose when the token expires: 30 days, 90 days or 1 year. Only an admin's token can last forever."
        self.assertEqual(out["never"], [refused, 0, "#tkExpiry"])
        self.assertEqual(out["demoted"], [refused, 0])
        self.assertNotIn('<option value="never"', out["demotedForm"])
        self.assertIn('<option value="never"', out["adminForm"])
        self.assertEqual(out["adminSent"], ["/api/v1/me/tokens", "POST", {"name": "mine", "scope": "admin", "expires_at": None}])
        self.assertIn("New service token", out["service"])
        self.assertEqual(out["serviceSent"], ["/api/v1/tokens", "POST", {"name": "codex", "scope": "write", "expires_at": None}])

    def test_resuming_a_form_after_signing_in_again(self):
        out = self.js(self.DOM + r"""
          const r = {};
          state.me = %(admin)s;
          saveDraft(draftOf('user', { username: 'carol', display_name: 'Carol <C>', role: 'viewer', password: 'PASSWORDPASSWORD' }));
          r.user = [resumeAccountDraft(), dlg.innerHTML, dlg.open, dlg.focused, Object.keys(store)];
          saveDraft(draftOf('service', { name: 'codex', scope: 'read', expiry: 'never' }));
          r.service = [resumeAccountDraft(), dlg.innerHTML];
          r.nothing = resumeAccountDraft();
          saveDraft(draftOf('user', { username: 'carol' })); state.me = { ...state.me, scope: 'write' };   // demoted meanwhile
          r.demoted = resumeAccountDraft();
          state.me = %(member)s;
          saveDraft(draftOf('token', { name: 'laptop', scope: 'write', expiry: '30' }));
          r.token = [resumeAccountDraft(), dlg.innerHTML];
          state.me = %(none)s; store[DRAFT_KEY] = '{}'; r.tokenFree = [resumeAccountDraft(), Object.keys(store)];
          print(JSON.stringify(r));""" % ME)
        ok, html, is_open, focus, keys = out["user"]
        self.assertTrue(ok and is_open)
        self.assertIn('value="carol"', html)
        self.assertIn('value="Carol &lt;C&gt;"', html)
        self.assertIn('<option value="viewer" selected>', html)
        self.assertNotIn("PASSWORDPASSWORD", html)
        self.assertIn("except the password: generate a new one.", html)
        self.assertEqual((focus, keys), ("#otp", []), "focus goes to the one field that is empty")
        self.assertTrue(out["service"][0])
        self.assertIn("New service token", out["service"][1])
        self.assertIn('<option value="never" selected>', out["service"][1])
        self.assertEqual((out["nothing"], out["demoted"]), (False, False))
        self.assertTrue(out["token"][0])
        self.assertIn('value="laptop"', out["token"][1])
        self.assertIn('<option value="30" selected>', out["token"][1])
        self.assertEqual(out["tokenFree"], [False, ["lesto.accountDraft"]], "without accounts nothing is read or opened")

    def test_secrets_have_no_way_out_of_the_page(self):
        """Static checks on js/accounts.js: no console, no localStorage, no page title or address; sessionStorage
        only through the draft helpers, whose fields are named and hold no password."""
        src = (JS_DIR / "accounts.js").read_text()
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith(("//", "*", "/**")))
        for word in ("console.", "localStorage", "document.title", "location.hash", "location.href", "history.", "prefSet", "alertErr"):
            self.assertNotIn(word, code, word)
        self.assertEqual(len(re.findall(r"sessionStorage\.", code)), 3, "saveDraft, dropDraft, takeDraft")
        fields = re.search(r"const DRAFT_FIELDS = (\{.*?\});", src).group(1)
        self.assertEqual(sorted(set(re.findall(r"'(\w+)'", fields))), ["display_name", "expiry", "name", "role", "scope", "username"])
        self.assertNotIn("type=\"password\"", src, "a one-time password is read out to someone: it is shown")
        main = MAIN.read_text()
        self.assertIn("wireUserMenu({ umTokens: () => myTokensDialog(), umUsers: () => usersDialog(), umAllTokens: () => allTokensDialog() });", main)
        self.assertIn("resumeAccountDraft();", main)


class RoleUiTests(UiLogicTestCase):
    """TKT-245: the page doesn't offer what the role can't do (the server refuses it anyway). Without accounts,
    and before the page knows who it is, everything shows as it always did."""
    MODULES = ("board", "workflows", "ticket-dialog", "filters", "feed", "session")
    FLOWS = "const flows = [{ id: 1, name: 'Default', visibility: 'all' }, { id: 2, name: 'Triage', visibility: 'selected' }];"

    def test_viewer_gets_a_read_only_board(self):
        out = self.js(r"""
          const r = {};
          const ps = [{ key: 'ACT', name: 'Active <1>' }];
          r.asBefore = [archivedBannerHtml({ archived: true }), emptyHtml(ps, can('write'), signedIn()), emptyHtml([], can('write'), signedIn())];
          state.me = %(none)s;
          r.none = [archivedBannerHtml({ archived: true }), emptyHtml(ps, can('write'), signedIn()), emptyHtml([], can('write'), signedIn())];
          state.me = %(viewer)s;
          r.viewer = [archivedBannerHtml({ archived: true }), emptyHtml(ps, can('write'), signedIn()), emptyHtml([], can('write'), signedIn())];
          state.me = %(member)s;
          r.member = [archivedBannerHtml({ archived: true }), emptyHtml(ps, can('write'), signedIn()), emptyHtml([], can('write'), signedIn())];
          print(JSON.stringify(r));""" % ME)
        self.assertEqual(out["asBefore"], out["none"], "unknown and token-free draw the same page")
        banner, pick, empty = out["none"]
        self.assertIn('id="unarchiveBtn"', banner)
        self.assertIn('id="emptyNewProject"', pick)
        self.assertIn("Active &lt;1&gt;", pick)
        self.assertIn("Create your first project to get a board.", empty)
        self.assertNotIn("emptyMenuBtn", pick + empty, "without accounts the empty page is as it was")
        banner, pick, empty = out["viewer"]
        self.assertIn("<b>Archived</b> · read-only", banner)
        self.assertNotIn("unarchiveBtn", banner)
        self.assertNotIn("emptyNewProject", pick + empty)
        self.assertIn('data-key="ACT"', pick)
        self.assertIn("A member or an admin creates the first project.", empty)
        self.assertIn('id="emptyMenuBtn"', empty, "phones reach the sidebar (and Sign out) through it")
        banner, pick, empty = out["member"]
        self.assertIn('id="unarchiveBtn"', banner)
        self.assertIn('id="emptyNewProject"', pick)
        self.assertIn('id="emptyMenuBtn"', pick)

    def test_workflow_field_by_role(self):
        out = self.js(self.FLOWS + r"""
          const p = { key: 'ACT', archived: false };
          print(JSON.stringify({ asBefore: workflowFieldHtml(flows, 2, p), admin: workflowFieldHtml(flows, 2, p, true),
            member: workflowFieldHtml(flows, 2, p, false), memberNew: workflowFieldHtml(flows, 1, undefined, false),
            memberArchived: workflowFieldHtml(flows, 2, { key: 'OLD', archived: true }, false) }));""")
        self.assertEqual(out["asBefore"], out["admin"])
        self.assertIn('id="pnewwf"', out["admin"])
        self.assertIn('id="pmanagewf"', out["admin"])
        self.assertNotIn("disabled", out["admin"])
        for name in ("member", "memberNew", "memberArchived"):
            self.assertNotIn("pnewwf", out[name], name)
            self.assertNotIn("pmanagewf", out[name], name)
        self.assertIn('id="pworkflow" disabled>', out["member"])
        self.assertIn("An admin changes a project's workflow.", out["member"])
        self.assertNotIn("disabled", out["memberNew"], "a member picks the workflow of a project they create")
        self.assertIn("Archived: unarchive the project", out["memberArchived"])
        self.assertIn('<label for="pworkflow">', out["member"])

    def test_writes_name_the_actor_only_without_accounts(self):
        """Every write of the page, both ways: `actor: "web"` on an instance without accounts (the principal is
        `local` for everyone, so the board names itself), nothing with a session (ADR-0017 §8)."""
        code = ApiTests.FAKE + r"""
          state.boardData = { project: { key: 'DEMO' }, columns: [{ tickets: [{ key: 'DEMO-1', status: 'backlog', position: 1 }] }] };
          // Every request the two writes make gets an answer, the refreshes after them too: moveToStatus doesn't
          // wait for its loadProjects(), and a rejection nobody handles ends the run in node (TKT-261).
          routes['/api/v1/projects/DEMO'] = [200, {}];
          routes['/api/v1/tickets/DEMO-1'] = [200, {}];
          routes['/api/v1/projects?limit=200'] = [200, { items: [{ key: 'DEMO' }], next_cursor: null }];
          (async () => {
            const r = {};
            for (const who of ['none', 'session']) {
              state.me = who === 'none' ? %(none)s : %(member)s;
              calls.length = 0;
              await setArchived('DEMO', true);
              await moveToStatus('DEMO-1', 'done');
              r[who] = calls.filter(c => c[1] !== 'GET').map(c => [c[0], c[2]]);
              r[who + 'Query'] = `/tickets/X?${pq({ actor: webActor() })}`;
            }
            return r;
          })().then(r => print(JSON.stringify(r)));""" % ME
        out = self.js(code, ("board", "dragdrop", "session", "api", "util"))
        self.assertEqual(out["none"], [["/api/v1/projects/DEMO", {"archived": True, "actor": "web"}],
                                       ["/api/v1/tickets/DEMO-1", {"status": "done", "actor": "web"}]])
        self.assertEqual(out["session"], [["/api/v1/projects/DEMO", {"archived": True}],
                                          ["/api/v1/tickets/DEMO-1", {"status": "done"}]])
        self.assertEqual((out["noneQuery"], out["sessionQuery"]), ("/tickets/X?actor=web", "/tickets/X?"))

    def test_no_module_sends_the_actor_web_itself(self):
        """The literal is in one place (session.js webActor); a write that spelled it out would be recorded with
        the agent "web" for a signed-in user."""
        for path in sorted(JS_DIR.glob("*.js")):
            if path.name == "session.js":
                continue
            with self.subTest(path.name):
                self.assertNotRegex(path.read_text(), r"actor:\s*'web'|actor=web|\.actor\s*=\s*'web'")
        self.assertEqual(len(re.findall(r"'web'", (JS_DIR / "session.js").read_text())), 2)  # webActor, isOwnActor


class LoginPageTests(UiLogicTestCase):
    """TKT-245: the login page's logic (js/login.js). Under the tests it wires nothing and asks nothing."""
    MODULES = ("login", "session", "api")

    def test_what_the_page_shows(self):
        out = self.js(r"""
          const otp = { principal: 'carol', scope: 'write', auth: 'session', user: { username: 'carol', must_change_password: true } };
          print(JSON.stringify({ views: [viewFor(null), viewFor(otp), viewFor(%(member)s), viewFor(%(none)s)], onLogin: state.onLoginPage }));""" % ME)
        self.assertEqual(out["views"], ["signin", "change", "board", "board"],
                         "an instance without accounts has nothing to sign in to: back to the board")
        self.assertTrue(out["onLogin"], "a 401 on this page is an answer, not a redirect")

    def test_sign_in_errors_in_words(self):
        out = self.js(r"""
          const f = (status, code, message) => new ApiFailure(message, status, code);
          print(JSON.stringify([signInError(f(401, 'unauthenticated', 'wrong username or password')),
            signInError(f(429, 'rate_limited', 'Too many sign-in attempts. Try again in 30 s.')),
            signInError(f(409, 'conflict', 'this server has no user accounts yet')),
            signInError(f(403, 'origin_not_allowed', 'a login must come from this site')),
            signInError(f(503, 'unavailable', 'too many logins at once; try again')),
            signInError(f(500, '', '')), signInError(new TypeError('Failed to fetch')),
            sentence('already fine.'), sentence(''), sentence(null)]));""")
        self.assertEqual(out[0], "Wrong username or password.")
        self.assertEqual(out[1], "Too many sign-in attempts. Try again in 30 s.",
                         "TKT-260: the server's sentence as it is, once")
        self.assertEqual(out[1].count("Too many"), 1)
        self.assertIn("lesto user add NAME --admin --local", out[2])
        self.assertIn("sudo lesto setup --first-admin", out[2], "TKT-335: the command of a service install")
        self.assertIn("not one the server accepts sign-ins from", out[3])
        self.assertEqual(out[4], "Too many logins at once; try again.")
        self.assertEqual(out[5], "Signing in failed (HTTP 500).")
        self.assertIn("can’t be reached", out[6])
        self.assertEqual(out[7:], ["Already fine.", "", ""])


class BootTests(UiLogicTestCase):
    """TKT-165: static/boot.js shows "Lesto couldn't load" and reloads with a cache-busting URL a few times when the
    module graph fails, and stays invisible when the app starts. The tests drive watch() with a stand-in window."""
    MODULES = ("boot",)
    FAKE = r"""
      const fakeWindow = (href) => {
        const timers = [], log = { replaced: [], history: [] };
        const el = tag => ({ tagName: tag.toUpperCase(), children: [], style: {}, attrs: {}, on: {}, textContent: '',
          setAttribute(k, v) { this.attrs[k] = v; }, addEventListener(t, f) { this.on[t] = f; },
          append(...c) { c.forEach(x => { x.parent = this; this.children.push(x); }); },
          remove() { this.parent.children = this.parent.children.filter(x => x !== this); },
          get firstChild() { return this.children[0]; } });
        const listeners = {}, docListeners = {};
        const loc = { href, get search() { const h = this.href.split('#')[0]; return h.includes('?') ? h.slice(h.indexOf('?')) : ''; },
                      replace(u) { log.replaced.push(u); } };
        const win = {
          location: loc, log, timers, listeners, docListeners,
          history: { state: null, replaceState(st, t, u) { log.history.push(u); loc.href = u; } },
          setTimeout(fn, ms) { timers.push({ fn, ms, live: true }); return timers.length; },
          clearTimeout(id) { if (id) timers[id - 1].live = false; },
          addEventListener(t, f, capture) { listeners[t] = { f, capture }; },
          document: { body: el('body'), createElement: el, addEventListener(t, f) { docListeners[t] = f; } },
        };
        win.run = ms => timers.filter(t => t.live && t.ms === ms).forEach(t => { t.live = false; t.fn(); });
        win.box = () => win.document.body.children.find(c => c.id === 'bootFail') || null;
        return win;
      };
      const moduleError = { target: { tagName: 'SCRIPT', type: 'module' } };
      const stamp = u => u.replace(/-t=\d+/, '-t=N');
    """

    def test_url_helpers(self):
        out = self.js(r"""const B = LestoBoot;
          print(JSON.stringify({
            attempt: ['', '?lesto-retry=3', '?a=1&lesto-retry=2', '?lesto-retry=x', '?xlesto-retry=4'].map(B.attempt),
            add: B.withAttempt('http://h/?a=1#DEMO', 2, 99), first: B.withAttempt('http://h/#LL', 1, 7),
            replace: B.withAttempt('http://h/?lesto-retry=1&lesto-retry-t=5&a=1#K', 2, 6),
            drop: B.withAttempt('http://h/?a=1&lesto-retry=2&lesto-retry-t=6#K', 0),
            dropAll: B.withAttempt('http://h/?lesto-retry=2&lesto-retry-t=6', 0),
            plans: [0, 1, 4, 5, 9].map(B.plan), limit: B.DELAYS.length,
            started: typeof B.started, autostart: B.boot }));""")
        self.assertEqual(out["attempt"], [0, 3, 2, 0, 0])
        self.assertEqual(out["add"], "http://h/?a=1&lesto-retry=2&lesto-retry-t=99#DEMO")  # the open project stays
        self.assertEqual(out["first"], "http://h/?lesto-retry=1&lesto-retry-t=7#LL")
        self.assertEqual(out["replace"], "http://h/?a=1&lesto-retry=2&lesto-retry-t=6#K")
        self.assertEqual(out["drop"], "http://h/?a=1#K")
        self.assertEqual(out["dropAll"], "http://h/")
        self.assertEqual(out["plans"], [{"delay": 2, "next": 1}, {"delay": 4, "next": 2}, {"delay": 30, "next": 5}, None, None])
        self.assertEqual(out["limit"], 5)  # about a minute of retries in all
        self.assertEqual(out["started"], "function")
        self.assertIsNone(out["autostart"], "under the tests the page's own watchdog is off")

    def test_nothing_shows_when_the_app_starts(self):
        out = self.js(self.FAKE + r"""
          const w = fakeWindow('http://h/#DEMO'), ctl = LestoBoot.watch(w);
          ctl.started(); w.docListeners.DOMContentLoaded(); w.run(0); w.run(LestoBoot.STALL_MS);
          print(JSON.stringify({ box: w.box(), replaced: w.log.replaced, history: w.log.history, capture: w.listeners.error.capture }));""")
        self.assertEqual(out, {"box": None, "replaced": [], "history": [], "capture": True})

    def test_a_missing_module_shows_the_message_and_retries(self):
        out = self.js(self.FAKE + r"""
          const w = fakeWindow('http://h/?a=1#DEMO'), ctl = LestoBoot.watch(w);
          w.listeners.error.f({ target: { tagName: 'IMG' } });    // a missing face photo is not the app failing
          const afterImg = w.box();
          w.listeners.error.f(moduleError); w.docListeners.DOMContentLoaded(); w.run(0);
          const box = w.box();
          const r = { afterImg, text: box.firstChild.textContent, role: box.attrs.role, button: box.children[1].textContent,
                      boxes: w.document.body.children.length, before: w.log.replaced.length };
          w.run(2000);
          r.replaced = w.log.replaced.map(stamp);
          print(JSON.stringify(r));""")
        self.assertIsNone(out["afterImg"])
        self.assertEqual(out["text"], "Lesto couldn’t load. Retrying…")
        self.assertEqual((out["role"], out["button"], out["boxes"], out["before"]), ("alert", "Reload", 1, 0))
        self.assertEqual(out["replaced"], ["http://h/?a=1&lesto-retry=1&lesto-retry-t=N#DEMO"])  # 2 s later, cache-busted

    def test_a_module_that_throws_is_caught_at_domcontentloaded(self):
        out = self.js(self.FAKE + r"""
          const w = fakeWindow('http://h/?lesto-retry=2&lesto-retry-t=1'), ctl = LestoBoot.watch(w);
          w.docListeners.DOMContentLoaded(); const early = w.box(); w.run(0);
          w.run(8000);
          print(JSON.stringify({ early, shown: !!w.box(), replaced: w.log.replaced.map(stamp) }));""")
        self.assertIsNone(out["early"], "the check waits a tick after DOMContentLoaded")
        self.assertTrue(out["shown"])
        self.assertEqual(out["replaced"], ["http://h/?lesto-retry=3&lesto-retry-t=N"])  # third retry, 8 s later

    def test_retries_stop_at_the_limit_and_reload_starts_over(self):
        out = self.js(self.FAKE + r"""
          const w = fakeWindow('http://h/?lesto-retry=5&lesto-retry-t=1#LL'), ctl = LestoBoot.watch(w);
          w.listeners.error.f(moduleError);
          const box = w.box(), pending = w.timers.filter(t => t.live).map(t => t.ms);
          box.children[1].on.click();
          print(JSON.stringify({ text: box.firstChild.textContent, pending, replaced: w.log.replaced.map(stamp) }));""")
        self.assertEqual(out["text"], "Lesto couldn’t load. Check that the server is running, then reload.")
        self.assertEqual(out["pending"], [], "no more automatic reloads")
        self.assertEqual(out["replaced"], ["http://h/?lesto-retry=1&lesto-retry-t=N#LL"])

    def test_recovery_clears_the_message_and_the_address_bar(self):
        out = self.js(self.FAKE + r"""
          const w = fakeWindow('http://h/?lesto-retry=2&lesto-retry-t=9#DEMO'), ctl = LestoBoot.watch(w);
          w.run(LestoBoot.STALL_MS);                     // a slow load shows the message ...
          const shown = !!w.box();
          ctl.started();                                 // ... and the app arriving late takes it away again
          w.run(4000);
          print(JSON.stringify({ shown, box: w.box(), replaced: w.log.replaced, history: w.log.history }));""")
        self.assertTrue(out["shown"])
        self.assertIsNone(out["box"])
        self.assertEqual(out["replaced"], [], "the pending retry is cancelled")
        self.assertEqual(out["history"], ["http://h/#DEMO"])

    def test_the_page_loads_the_watchdog_first_and_the_app_reports_in(self):
        html = (ROOT / "static" / "index.html").read_text()
        self.assertLess(html.index('<script src="/static/boot.js"></script>'),
                        html.index('<script type="module" src="/static/js/main.js"></script>'))
        self.assertIn("\n/** @type {any} */ (globalThis).LestoBoot?.started();\n", MAIN.read_text())
        self.assertIsNone(re.search(r"^\s*(import|export)\s", BOOT.read_text(), re.M), "a classic script: no import/export")


if __name__ == "__main__":
    unittest.main()
