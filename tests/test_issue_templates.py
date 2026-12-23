"""The public repository's issue forms, .github/ISSUE_TEMPLATE/ (TKT-289).

A form GitHub can't read is dropped from the "New issue" chooser without a word, and nothing in the suite would
notice. GitHub's parser isn't here and the suite has no YAML library (like tests/test_github_workflow.py), so
parse() below reads the small part of YAML these files use and refuses everything else: a file that needs more
fails here, and is then either simplified or this parser taught.

Checked: every file parses; the forms have the keys GitHub requires (name, description, a body with at least one
field, unique ids, a label on every field); the bug and install forms ask what the maintainer needs to reproduce
(version, install kind, OS, how it was started) and warn about tokens and personal data where logs are pasted; the
chooser sends questions to Discussions Q&A and vulnerabilities to private reporting, in the public repository.
Mutations shows that each rule catches its breach. How GitHub renders the forms is not tested here.
"""
import re
import unittest

from harness import ROOT

FOLDER = ROOT / ".github" / "ISSUE_TEMPLATE"
PUBLIC_REPO_URL = "https://github.com/LosBandolero/lesto-agentic-board"
FORMS = ("bug_report.yml", "feature_request.yml", "install_help.yml")
FILES = tuple(sorted(FORMS + ("config.yml",)))
# No `assignees` or `projects`: a form names no person and no board.
FORM_KEYS = {"name", "description", "title", "labels", "body"}
# The labels the public repository has (GitHub's defaults). A label it doesn't have is dropped silently.
REPO_LABELS = {"bug", "documentation", "enhancement", "question", "help wanted", "good first issue"}
FIELD_TYPES = {
    "markdown": {"value"},
    "textarea": {"label", "description", "placeholder", "value", "render"},
    "input": {"label", "description", "placeholder", "value"},
    "dropdown": {"label", "description", "options", "multiple", "default"},
    "checkboxes": {"label", "description", "options"},
}
# What the bug and install forms must ask for, by field id (the ticket's list).
MUST_ASK = ("version", "install", "os", "started")
INSTALL_KINDS = ("pipx", "virtual environment", "uvx", "clone", "release zip")
WARNING = "Remove API tokens, passwords, hostnames and personal data first: this issue is public."


class Unreadable(Exception):
    pass


def scalar(text, where):
    """One value written on a key's own line: "quoted", true/false, a ["flow", "list"] of quoted strings, or
    plain text that YAML reads as the same string we do."""
    if len(text) >= 2 and text[0] == text[-1] == '"':
        inner = text[1:-1]
        if '"' in inner or "\\" in inner:
            raise Unreadable(f"{where}: quotes or backslashes inside a quoted string")
        return inner
    if text in ("true", "false"):
        return text == "true"
    if text.startswith("["):
        if not text.endswith("]"):
            raise Unreadable(f"{where}: a list that does not end on its line")
        return [scalar(item.strip(), where) for item in text[1:-1].split(",") if item.strip()]
    if (text[0] in "\"'&*!|>%@`{}],#?-" or ": " in text or " #" in text or text.endswith(":")
            or re.fullmatch(r"(?i)null|~|yes|no|on|off|true|false|[-+]?[\d.][\d._eE+-]*", text)):
        raise Unreadable(f"{where}: {text!r} needs quotes")
    return text


def parse(text):
    """The file as dicts, lists and strings. Raises Unreadable for anything outside the YAML these files use."""
    lines = text.split("\n")
    if "\t" in text:
        raise Unreadable("a tab")

    def indent_of(i):
        return len(lines[i]) - len(lines[i].lstrip(" "))

    def skip(i):
        while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith("#")):
            i += 1
        return i

    def block_scalar(i, parent):
        """The lines under `key: |`, deeper than the key, without their common indent; one newline at the end."""
        body = []
        while i < len(lines) and (not lines[i].strip() or indent_of(i) > parent):
            body.append(lines[i])
            i += 1
        filled = [ln for ln in body if ln.strip()]
        if not filled:
            raise Unreadable(f"line {i}: an empty block")
        cut = min(len(ln) - len(ln.lstrip(" ")) for ln in filled)
        return "\n".join(ln[cut:] for ln in body).rstrip("\n") + "\n", i

    def value(rest, i, indent):
        """The value of a key whose line ended in `rest`; `i` is the next line."""
        where = f"line {i}"
        if rest == "|":
            return block_scalar(i, indent)
        if rest:
            return scalar(rest, where), i
        j = skip(i)
        if j >= len(lines) or indent_of(j) < indent or (indent_of(j) == indent and not lines[j].lstrip().startswith("- ")):
            raise Unreadable(f"{where}: a key without a value")
        return node(j, indent_of(j))

    def mapping(i, indent, first=None):
        out = {}
        while True:
            if first is None:
                i = skip(i)
                if i >= len(lines) or indent_of(i) < indent:
                    return out, i
                if indent_of(i) > indent:
                    raise Unreadable(f"line {i + 1}: indented too far")
                line, i = lines[i][indent:], i + 1
            else:
                line, first = first, None
            m = re.match(r"([A-Za-z_][\w-]*):(?: (.*))?$", line.rstrip())
            if not m:
                raise Unreadable(f"line {i}: not `key: value`: {line!r}")
            if m.group(1) in out:
                raise Unreadable(f"line {i}: the key {m.group(1)!r} is there twice")
            out[m.group(1)], i = value((m.group(2) or "").strip(), i, indent)

    def sequence(i, indent):
        out = []
        while True:
            i = skip(i)
            if i >= len(lines) or indent_of(i) < indent:
                return out, i
            line = lines[i][indent:]
            if indent_of(i) > indent or not line.startswith("- "):
                raise Unreadable(f"line {i + 1}: not a list item: {lines[i]!r}")
            item = line[2:].strip()
            if re.match(r"[A-Za-z_][\w-]*:( |$)", item):
                one, i = mapping(i + 1, indent + 2, first=item)
            else:
                one, i = scalar(item, f"line {i + 1}"), i + 1
            out.append(one)

    def node(i, indent):
        return sequence(i, indent) if lines[i].lstrip().startswith("- ") else mapping(i, indent)

    start = skip(0)
    if start >= len(lines) or indent_of(start) != 0:
        raise Unreadable("no top-level key")
    doc, end = mapping(start, 0)
    if skip(end) < len(lines):
        raise Unreadable(f"line {end + 1}: could not be read")
    return doc


def text_of(value):
    return value.strip() if isinstance(value, str) else ""


def form_problems(text):
    try:
        doc = parse(text)
    except Unreadable as e:
        return [f"unreadable: {e}"]
    out = [f"top-level key {k!r} is not allowed" for k in sorted(set(doc) - FORM_KEYS)]
    out += [f"`{k}` is missing or empty" for k in ("name", "description") if not text_of(doc.get(k))]
    labels = doc.get("labels", [])
    if not isinstance(labels, list) or set(labels) - REPO_LABELS:
        out.append(f"labels {labels!r}: not all are labels of the public repository")
    body = doc.get("body")
    if not isinstance(body, list) or not body:
        return out + ["`body` is missing or empty"]
    ids = []
    for n, field in enumerate(body, 1):
        if not isinstance(field, dict) or field.get("type") not in FIELD_TYPES:
            out.append(f"field {n}: no known `type`")
            continue
        kind, attrs = field["type"], field.get("attributes")
        where = f"field {n} ({field.get('id', kind)})"
        out += [f"{where}: key {k!r} is not allowed" for k in sorted(set(field) - {"type", "id", "attributes", "validations"})]
        if not isinstance(attrs, dict):
            out.append(f"{where}: no `attributes`")
            continue
        out += [f"{where}: attribute {k!r} is not one of a {kind}" for k in sorted(set(attrs) - FIELD_TYPES[kind])]
        if kind == "markdown":
            if not text_of(attrs.get("value")):
                out.append(f"{where}: no `value`")
            if "id" in field or "validations" in field:
                out.append(f"{where}: markdown takes no id or validations")
            continue
        if not text_of(attrs.get("label")):
            out.append(f"{where}: no `label`")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", str(field.get("id", ""))):
            out.append(f"{where}: no `id`, or one with other characters than letters, digits, - and _")
        ids.append(field.get("id"))
        if kind in ("dropdown", "checkboxes"):
            options = attrs.get("options")
            if not isinstance(options, list) or not options or len(set(map(str, options))) != len(options):
                out.append(f"{where}: `options` is missing, empty or has a duplicate")
        validations = field.get("validations", {})
        if not isinstance(validations, dict) or set(validations) - {"required"} \
                or not isinstance(validations.get("required", False), bool):
            out.append(f"{where}: `validations` may only hold `required: true|false`")
    if not ids:
        out.append("no field to fill in: a form of markdown only is not shown")
    out += [f"the id {i!r} is there twice" for i in sorted({i for i in ids if ids.count(i) > 1}, key=str)]
    return out


def asks_problems(text):
    """The bug and install forms: what the maintainer needs before a report can be reproduced."""
    try:
        fields = {f.get("id"): f for f in parse(text).get("body", []) if isinstance(f, dict)}
    except Unreadable as e:
        return [f"unreadable: {e}"]
    out = []
    for wanted in MUST_ASK:
        field = fields.get(wanted)
        if not field or field.get("validations", {}).get("required") is not True:
            out.append(f"`{wanted}` is not asked, or not required")
    options = " ".join(fields.get("install", {}).get("attributes", {}).get("options", []))
    out += [f"the install kinds lack {kind!r}" for kind in INSTALL_KINDS if kind not in options]
    if "`lesto --version`" not in fields.get("version", {}).get("attributes", {}).get("description", ""):
        out.append("`version` does not say how to find it (lesto --version)")
    pasted = [f for f in fields.values() if f.get("type") == "textarea" and f.get("attributes", {}).get("render")]
    if not pasted:
        out.append("no field for logs or output")
    for field in pasted:
        if WARNING not in " ".join(field["attributes"].get("description", "").split()):
            out.append(f"`{field.get('id')}` takes logs without the warning about tokens and personal data")
    return out


def config_problems(text):
    try:
        doc = parse(text)
    except Unreadable as e:
        return [f"unreadable: {e}"]
    out = [f"top-level key {k!r} is not allowed" for k in sorted(set(doc) - {"blank_issues_enabled", "contact_links"})]
    if not isinstance(doc.get("blank_issues_enabled"), bool):
        out.append("`blank_issues_enabled` must be true or false")
    links = doc.get("contact_links")
    if not isinstance(links, list) or not links:
        return out + ["`contact_links` is missing or empty"]
    urls = []
    for n, link in enumerate(links, 1):
        if not isinstance(link, dict) or set(link) != {"name", "url", "about"} or not all(map(text_of, link.values())):
            out.append(f"link {n}: needs exactly name, url and about")
            continue
        urls.append(link["url"])
        if not link["url"].startswith(PUBLIC_REPO_URL + "/"):
            out.append(f"link {n}: {link['url']} is not in the public repository")
    for what, url in (("questions", PUBLIC_REPO_URL + "/discussions/categories/q-a"),
                      ("vulnerabilities", PUBLIC_REPO_URL + "/security/advisories/new")):
        if url not in urls:
            out.append(f"no link for {what}: {url}")
    return out


def read(name):
    return (FOLDER / name).read_text(encoding="utf-8")


class Parser(unittest.TestCase):
    def test_reads_the_yaml_the_forms_use(self):
        doc = parse('# a comment\nname: Bug report\ntitle: "Bug: "\nlabels: ["bug", "question"]\non: false\n'
                    "body:\n  - type: markdown\n    attributes:\n      value: |\n        One: two.\n\n"
                    "          # not a comment\n        Three\n\n  - type: dropdown\n    id: a-b\n    attributes:\n"
                    "      options:\n        - First (one)\n        - Second\n    validations:\n      required: true\n")
        self.assertEqual(doc, {
            "name": "Bug report", "title": "Bug: ", "labels": ["bug", "question"], "on": False,
            "body": [{"type": "markdown", "attributes": {"value": "One: two.\n\n  # not a comment\nThree\n"}},
                     {"type": "dropdown", "id": "a-b", "attributes": {"options": ["First (one)", "Second"]},
                      "validations": {"required": True}}]})

    def test_refuses_what_it_would_read_differently_from_yaml(self):
        for bad in ("name: a: b\n", "name: a #b\n", "name: 'a'\n", "name: yes\n", "name: 1.5\n", "name: &a b\n",
                    "name: \"a\\n\"\n", "name: [a\n", "name:\n", "name: a\nname: b\n", "name: a\n  more: b\n",
                    "\tname: a\n", "name: >\n  a\n", "- a\n", "name: a\nb\n", "body:\n  - a\n   - b\n",
                    "name: a\n---\nname: b\n", "name: {a: b}\n", "name: *a\n", "name: null\n", ""):
            with self.assertRaises(Unreadable, msg=repr(bad)):
                parse(bad)


class Templates(unittest.TestCase):
    def test_the_folder_holds_exactly_these_files(self):
        """A file the checks below don't read would be a form nobody checked."""
        self.assertEqual(sorted(p.name for p in FOLDER.iterdir()), list(FILES))

    def test_every_form_parses_and_has_the_required_keys(self):
        for name in FORMS:
            self.assertEqual(form_problems(read(name)), [], name)

    def test_the_forms_have_different_names(self):
        names = [parse(read(name))["name"] for name in FORMS]
        self.assertEqual(len(set(names)), len(FORMS), names)

    def test_the_bug_and_install_forms_ask_what_is_needed_to_reproduce(self):
        for name in ("bug_report.yml", "install_help.yml"):
            self.assertEqual(asks_problems(read(name)), [], name)

    def test_the_chooser_sends_questions_and_vulnerabilities_elsewhere(self):
        self.assertEqual(config_problems(read("config.yml")), [])

    def test_the_security_link_is_the_one_security_md_describes(self):
        """SECURITY.md says: private vulnerability reporting in the public repository. The chooser opens it."""
        security = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
        self.assertIn("private vulnerability reporting", security)
        self.assertIn(PUBLIC_REPO_URL, security)

    def test_no_file_names_a_person_or_a_machine(self):
        for name in FILES:
            text = read(name)
            self.assertNotRegex(text, r"(?i)assignees|@[a-z0-9-]+|\.ts\.net|/Users/|/home/", name)
            for url in re.findall(r"https?://[^\s)\"']+", text):
                self.assertTrue(url.startswith(PUBLIC_REPO_URL + "/"), f"{name}: {url}")


class Mutations(unittest.TestCase):
    """Each rule catches its breach: the same checks on a file with one thing wrong."""

    def breach(self, check, name, old, new, expect, count=1):
        text = read(name)
        self.assertEqual(text.count(old), count, f"{old!r} is not in {name} {count} time(s)")
        found = check(text.replace(old, new))
        self.assertTrue(any(expect in p for p in found), f"{old!r} -> {new!r}: expected {expect!r} in {found}")

    def test_a_broken_form_is_found(self):
        for old, new, expect in (
                ("name: Bug report\n", "", "`name` is missing"),
                ("description: Something in Lesto does not work as the docs or the board say it should.\n", "",
                 "`description` is missing"),
                ('labels: ["bug"]', 'labels: ["bug", "triage"]', "not all are labels"),
                ('title: "Bug: "', 'title: "Bug: "\nassignees: ["someone"]', "'assignees' is not allowed"),
                ("    id: what-happened\n", "", "no `id`"),
                ("    id: os\n", "    id: version\n", "'version' is there twice"),
                ("      label: Lesto version\n", "", "no `label`"),
                ("  - type: input\n    id: version", "  - type: text\n    id: version", "no known `type`"),
                ("      render: text\n", "      render: text\n      options:\n        - a\n", "'options' is not one of a textarea"),
                ("        - SQLite (the default)\n        - PostgreSQL\n", "        - SQLite\n        - SQLite\n", "has a duplicate"),
                ("label: What happened?", "label: What happened: exactly?", "unreadable"),
                ("      placeholder: \"0.6.8\"\n", "      placeholder: 0.6.8\n", "needs quotes"),
                ("    id: more\n", "    id: more\n    required: true\n", "key 'required' is not allowed"),
        ):
            self.breach(form_problems, "bug_report.yml", old, new, expect)
        self.breach(form_problems, "bug_report.yml", "      required: true\n", "      required: yes\n", "unreadable", count=5)
        only_markdown = read("bug_report.yml").split("  - type: textarea")[0]
        self.assertIn("no field to fill in: a form of markdown only is not shown", form_problems(only_markdown))
        self.assertEqual(form_problems("name: x\ndescription: y\n"), ["`body` is missing or empty"])

    def test_a_form_that_stops_asking_is_found(self):
        for name in ("bug_report.yml", "install_help.yml"):
            for old, new, expect, count in (
                    ("    id: version\n", "    id: release\n", "`version` is not asked", 1),
                    ("    id: started\n", "    id: how\n", "`started` is not asked", 1),
                    ("        - uvx (uvx lesto serve)\n", "", "lack 'uvx'", 1),
                    ("        - PyPI with pip in a virtual environment\n", "", "lack 'virtual environment'", 1),
                    ("        **Remove API tokens, passwords, hostnames and personal data first: this issue is public.**\n",
                     "", "without the warning", 1),
                    ("      render: text\n", "", "no field for logs", 1),
                    ("The output of `lesto --version`", "The version", "does not say how to find it", 1),
            ):
                self.breach(asks_problems, name, old, new, expect, count)

    def test_a_chooser_that_leads_elsewhere_is_found(self):
        for old, new, expect in (
                ("blank_issues_enabled: false", "blank_issues_enabled: maybe", "must be true or false"),
                ("lesto-agentic-board/discussions", "lesto/discussions", "is not in the public repository"),
                ("/discussions/categories/q-a", "/discussions", "no link for questions"),
                ("/security/advisories/new", "/issues/new", "no link for vulnerabilities"),
                ("    about: Ask in Discussions", "    hint: Ask in Discussions", "needs exactly name, url and about"),
                ("contact_links:", "links:", "'links' is not allowed"),
        ):
            self.breach(config_problems, "config.yml", old, new, expect)


if __name__ == "__main__":
    unittest.main()
