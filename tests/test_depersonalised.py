"""TKT-60: the code, tests, docs and examples name no one's machine, home, tailnet or email.

Some paths must not be tracked at all (owner, 2026-11-12): the local Claude notes (CLAUDE.md), the CI host's ops
(ops/, now in the host's private ops repo) and perf dumps (docs/perf/). .gitignore keeps them out, and
OUT_OF_REPO checks that nothing under them is tracked.

Every tracked text file is searched for FORBIDDEN, except ALLOWED_PATHS (files that exist only for one machine by
design, or are someone else's work in progress) and ALLOWED_LINES (one known string in one file, with the reason).
This file is searched too and ships in the public tree (TKT-236), so its patterns are written so that they do not
match their own source (`[x]` classes, split literals).
Neutral placeholders take their place elsewhere: `<live-host>`, `<owner>`, `<checkout>`, `<tailnet>.ts.net`,
`/path/to/lesto`, example keys such as `DEMO-1`. Machine settings live in data/config.env (gitignored), under
~/.config/lesto/ (bin/deploy's target) or in the host's private ops repo. The pre-rename names (baton,
ticketing) the code still accepts are not personal and stay.

The public tree (TKT-236): bin/export-public builds it from this repository minus a manifest of owner-local paths.
It is recognised by the missing bin/export-public. There this file also checks that the removed paths are gone and
that no bot token, chat id, address (but the one published security contact), home folder or iCloud folder is left.
"""
import os
import re
import shutil
import subprocess
import unittest

from harness import ROOT

# What identifies the owner or their machines. The author/copyright holder's name is attribution, not a machine
# detail, so only the lowercase login name is forbidden. Each pattern has one letter in a class so that it does not
# match its own source line.
PERSONAL = (r"(?i:mac[ -]?min[i])|(?i:\bbab[e]\b)|(?i:tail05d08[0])|(?i:leatherlux[e])|(?i:\bth[j]\b)|(?i:/Users/grigo[r])"
            r"|(?i:grigoravagya[n])|(?i:grigavag[@])|\bgrigo[r]\b")
# The live checkout's folder under the owner's home (its name before TKT-184 and after it).
FOLDERS = r"(?i:Projects/(?:baton|lesto))"
FORBIDDEN = re.compile(PERSONAL + "|" + FOLDERS)
FORBIDDEN_BUT_FOLDERS = re.compile(PERSONAL)

# Files that name the checkout folders by design. Everything else in PERSONAL stays forbidden in them, so the
# owner's login and host are still placeholders there (`<owner>`, `<live-host>`).
FOLDERS_ALLOWED = {
    "docs/runbooks/rename-checkout.md": "the one-off rename of the live checkout (TKT-184): the old and new folder",
}

# Never tracked (owner, 2026-11-12): exact paths, or folders ending in "/". Each is also in .gitignore.
OUT_OF_REPO = {
    "CLAUDE.md": "notes for local Claude sessions on the owner's machines; kept on disk, gitignored",
    "ops/": "the host's setup (deploy target, the retired Jenkins): the host's private ops repo",
    "docs/perf/": "perf dumps (TKT-139 query plans): kept outside the repo",
}

ALLOWED_PATHS = {
    "data/": "the live instance's data and config.env (gitignored; listed for completeness)",
    ".claude/": "the owner's agent files",
}
ALLOWED_LINES = {
    ("ci/dco", "WARN_ONLY=" "grigavag" "@gmail.com"):
        "the maintainer's DCO grace until the public launch; inside an owner-local block, so not in the public tree",
}

# The one address the public tree may carry (owner decision, TKT-241): the private security contact in SECURITY.md.
PUBLISHED_CONTACT = ("SECURITY.md", "grigavag" "@gmail.com")

# Owner-local paths bin/export-public leaves out of the public tree (bin/export-public.manifest, its `remove`
# entries; tests/test_export_public.py keeps the two lists equal). Folders end in "/".
REMOVED_FROM_PUBLIC = (
    ".claude/", "CLAUDE.md", "bin/deploy", "bin/deploy.py", "docs/runbooks/deploy.md", "tests/test_deploy.py",
    "foreman.yml", "tests/test_foreman_yml.py", "docs/runbooks/foreman.md", "ci/test-macos",
    "docs/runbooks/retire-jenkins.md", "docs/runbooks/rename-checkout.md", "bin/backfill-releases",
    "bin/migrate-blocked-labels", "docs/superpowers/", "docs/adr/0012-ci-cd-on-local-jenkins.md",
    "static/faces/PROVENANCE.md", "docs/internal/",
    "bin/export-public", "bin/export-public.manifest",
    "tests/test_export_public.py", "docs/runbooks/export-public.md",
    "bin/carry-back", "tests/test_carry_back.py", "docs/runbooks/carry-back.md",
    "bin/foreman_gate.py", "tests/test_foreman_gate.py", "tests/foreman_stub.py", "bin/release", "bin/build-release",
    "tests/test_release.py", "tests/test_build_release.py", "docs/runbooks/release.md",
)
# This is the public tree when the export tool is not in it.
PUBLIC_TREE = not (ROOT / "bin" / "export-public").exists()

# Checked in the public tree only: what must never be published.
BOT_TOKEN = re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b")
CHAT_ID = re.compile(r"(?i)chat[_ -]?id\W{0,8}(-?\d{9,})")
FAKE_CHAT_IDS = {"-100200300"}                 # tests/test_people_api.py's made-up group id
# An address ends in a letters-only top-level label: that skips `user@127.0.0.1`, `python@3.10` and `pkg@X.Y.Z`.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})\b(?![.\w-])")
PLACEHOLDER_DOMAIN = re.compile(r"(?i)(?:[a-z0-9-]+\.)*(?:example(?:\.(?:com|net|org))?|invalid|internal|test|localhost|rds\.amazonaws\.com)"
                                r"|users\.noreply\.github\.com")
HOME_PATH = re.compile(r"(?:/Users|/home)/([A-Za-z0-9._-]+)")
PLACEHOLDER_HOMES = {"me", "you", "user", "alice", "bob", "jenkins", "ci", "foreman", "Shared", "runner", "ubuntu"}
# The owner's deploy and CI flow, by name: nothing that stays in the public tree may describe it (TKT-236, QA). Held
# files and the ADRs (the decision record) are exempt; the export tool's own check covers links and removed paths.
OWNER_FLOW = re.compile(r"--approval[= ]telegram|runbooks/deploy\.md|foreman\.yml|bin/deploy\b|ADR-0016")
OWNER_FLOW_EXEMPT = ("docs/adr/", "tests/", "bin/foreman_gate.py")
# A link to the private repository (TKT-241): dead for everyone but the owner. The public one is lesto-agentic-board.
# Naming the private repository without a link (the ADRs, the CI workflow's guard) is fine.
PRIVATE_REPO_URL = re.compile(r"github\.com[/:]LosBandoler[o]/lesto(?![\w-])")
ICLOUD_FOLDER = re.compile(r"Mobile Documents/com~apple~CloudDocs/\w")


def walked_files():
    """Every file of a tree that is not a checkout (the export: git archive leaves no .git)."""
    skip = {".git", ".venv", "node_modules", "__pycache__", "data"}
    found = []
    for base, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in skip]
        found += [os.path.relpath(os.path.join(base, f), ROOT).replace(os.sep, "/") for f in files]
    return sorted(found)


def is_checkout():
    if not shutil.which("git"):
        return False
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    return out.returncode == 0 and os.path.realpath(out.stdout.strip()) == os.path.realpath(ROOT)


def tracked_files():
    if not is_checkout():
        if PUBLIC_TREE:     # the export has no .git: every file in it is a file it publishes
            return walked_files()
        raise unittest.SkipTest("needs git (the slim Linux CI images; the macOS stage runs this check)")
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, timeout=60)
    if out.returncode:
        raise unittest.SkipTest("not a git checkout")
    return [f for f in out.stdout.split("\0") if f]


def hits(path, text):
    found = []
    pattern = FORBIDDEN_BUT_FOLDERS if path in FOLDERS_ALLOWED else FORBIDDEN
    for n, line in enumerate(text.splitlines(), 1):
        if (path, line.strip()) in ALLOWED_LINES:
            continue
        if path == PUBLISHED_CONTACT[0]:
            line = re.sub(re.escape(PUBLISHED_CONTACT[1]), "", line, flags=re.IGNORECASE)
        if pattern.search(line):
            found.append(f"{path}:{n}: {line.strip()[:120]}")
    return found


# Spells out bad examples of what public_hits() looks for (fake ones), so it is not searched by it. hits() still is.
PUBLIC_HITS_EXEMPT = {"tests/test_depersonalised.py"}


def public_hits(path, text):
    """What the public tree must not hold on top of hits(): bot tokens, chat ids, addresses, real home and iCloud
    folders. The one published security contact is let through in SECURITY.md."""
    found = []
    if path in PUBLIC_HITS_EXEMPT:
        return found
    for n, line in enumerate(text.splitlines(), 1):
        if path == PUBLISHED_CONTACT[0]:
            line = re.sub(re.escape(PUBLISHED_CONTACT[1]), "", line, flags=re.IGNORECASE)
        why = []
        if BOT_TOKEN.search(line):
            why.append("a Telegram bot token")
        if any(m.group(1).lstrip("-") not in {f.lstrip("-") for f in FAKE_CHAT_IDS} for m in CHAT_ID.finditer(line)):
            why.append("a chat id")
        if any(not PLACEHOLDER_DOMAIN.fullmatch(m.group(1)) for m in EMAIL.finditer(line)):
            why.append("an address")
        if any(m.group(1) not in PLACEHOLDER_HOMES and not m.group(1).startswith("<") for m in HOME_PATH.finditer(line)):
            why.append("a home folder")
        if ICLOUD_FOLDER.search(line):
            why.append("an iCloud folder")
        if why:
            found.append(f"{path}:{n}: {' and '.join(why)}: {line.strip()[:100]}")
    return found


def under(path, paths):
    return any(path == p or (p.endswith("/") and path.startswith(p)) for p in paths)


def allowed(path):
    return under(path, ALLOWED_PATHS)


class Depersonalised(unittest.TestCase):
    def test_no_personal_strings_outside_the_allowlist(self):
        found = []
        for path in tracked_files():
            if allowed(path):
                continue
            try:
                text = (ROOT / path).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):   # binaries (fixtures, images)
                continue
            found += hits(path, text)
        self.assertEqual(found, [], "personal names, hosts or paths: use a placeholder or config (TKT-60)")

    def test_the_pattern_catches_what_it_should(self):
        for bad in ("the Mac " "mini", "mac-" "mini.local", "on bab" "e", "https://bab" "e.x/", "x.tail05d0" "80.ts.net",
                    "LeatherLu" "xe", "TH" "J-12", "/Users/grigo" "ravagyan/x", "~/Projects/" "baton", "~/Projects/" "lesto",
                    "user 'grigo" "r'", "grigavag" "@gmail.com"):
            self.assertTrue(hits("x", bad), bad)
        for fine in ("Copyright " "Grigor" " Avagyan", "<live-host>.<tailnet>.ts.net",
                     "BATON_URL", "data/baton.db", "DEMO-1", "/path/to/lesto", "babel", "github.com/LosBandolero/lesto-agentic-board",
                     "-Users-<owner>-Projects-baton"):
            self.assertFalse(hits("x", fine), fine)

    def test_the_rename_runbook_may_name_the_folders_and_nothing_else(self):
        """TKT-184: docs/runbooks/rename-checkout.md names the old and the new folder; the owner's login,
        host and tailnet stay placeholders in it, and no other file gets the folders."""
        for path in FOLDERS_ALLOWED:
            self.assertFalse(hits(path, "mv ~/Projects/" "baton ~/Projects/" "lesto"), path)
            self.assertTrue(hits(path, "cd /Users/grigo" "ravagyan/Projects/" "lesto"), path)
            self.assertTrue(hits(path, "on bab" "e"), path)
            if not PUBLIC_TREE:
                self.assertTrue((ROOT / path).exists(), f"{path}: drop the stale allowance")
        self.assertTrue(hits("docs/runbooks/other.md", "mv ~/Projects/" "baton ~/Projects/" "lesto"))

    def test_owner_only_paths_are_not_tracked(self):
        tracked = [p for p in tracked_files() if under(p, OUT_OF_REPO)]
        self.assertEqual(tracked, [], "owner-only paths must stay out of the repo (TKT-60): untrack them")

    def test_owner_only_paths_are_gitignored(self):
        ignore = [l.strip() for l in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()]
        for path in OUT_OF_REPO:
            self.assertIn("/" + path, ignore, f".gitignore must hold /{path} (TKT-60)")

    def test_allowlisted_lines_still_exist(self):
        """An allowance for a line that is gone must go too, so the list can only shrink to nothing."""
        if PUBLIC_TREE:
            raise unittest.SkipTest("the allowed lines are in owner-local blocks: not in the public tree")
        for path, line in ALLOWED_LINES:
            text = (ROOT / path).read_text(encoding="utf-8")
            self.assertIn(line, [l.strip() for l in text.splitlines()], f"{path}: drop the stale allowance")

    def test_the_public_pattern_catches_what_it_should(self):
        """TKT-236: bot tokens, chat ids, addresses, real home and iCloud folders; placeholders pass."""
        token = "123456789:" + "A" * 35
        for bad in (f"token = {token}", "telegram_chat_id: 1234567890", "chat id -1001234567890", "mail me@gmail.com",
                    "/Users/someone/Projects/x", "/home/realuser/lesto",
                    "~/Library/Mobile Documents/com~apple~CloudDocs/Board"):
            self.assertTrue(public_hits("x", bad), bad)
        for fine in ("123456:TEST-fake-token_not-a-real-one", '"telegram_chat_id": "100001"', "telegram_chat_id -100200300",
                     "lesto@db.internal", "u@db.example.com", "jane@example.com", "1+jane@users.noreply.github.com",
                     "/Users/<owner>/<checkout>", "/Users/me/Library", "/home/alice/lesto",
                     "refuses ~/Library/Mobile Documents (iCloud Drive)"):
            self.assertFalse(public_hits("x", fine), fine)
        contact = "grigavag" "@gmail.com"
        self.assertFalse(public_hits("SECURITY.md", f"Write to {contact} privately"))
        self.assertTrue(public_hits("README.md", f"Write to {contact} privately"))
        self.assertTrue(public_hits("SECURITY.md", f"{contact} and other@gmail.com"))

    def test_no_link_to_the_private_repository(self):
        """TKT-241: pyproject.toml, the changelog's links and the web app's Help menu pointed at the private repository.
        Only files that never leave it (the manifest's removed paths) may give its address, e.g. the CI's git URL."""
        base = "github.com/LosBandolero/" "lesto"
        for bad in (f"https://{base}", f"https://{base}/issues", f"https://{base}.git", f"git@github.com:LosBandolero/" "lesto.git",
                    f"[0.2.0]: https://{base}/compare/v0.1.0...v0.2.0"):
            self.assertTrue(PRIVATE_REPO_URL.search(bad), bad)
        for fine in (f"https://{base}-agentic-board", f"https://{base}-agentic-board/issues", "`LosBandolero/" "lesto` is private"):
            self.assertFalse(PRIVATE_REPO_URL.search(fine), fine)
        found = []
        for path in tracked_files():
            if under(path, REMOVED_FROM_PUBLIC) or under(path, ALLOWED_PATHS):
                continue
            try:
                text = (ROOT / path).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            found += [f"{path}:{n}" for n, line in enumerate(text.splitlines(), 1) if PRIVATE_REPO_URL.search(line)]
        self.assertEqual(found, [], "link to https://github.com/LosBandolero/lesto-agentic-board (TKT-241)")

    def test_the_removed_paths_are_gone_from_the_public_tree(self):
        if not PUBLIC_TREE:
            raise unittest.SkipTest("checked in the export only: the private tree keeps these")
        present = [p for p in REMOVED_FROM_PUBLIC if (ROOT / p).exists()]
        self.assertEqual(present, [], "owner-local paths are back in the public tree (TKT-236)")

    def test_no_file_names_the_owner_in_full(self):
        """Owner decision (2026-12-16): the public tree credits "the project maintainer", not a personal name."""
        name = re.compile(r"grigo[r]\W{0,3}avagya[n]", re.IGNORECASE)
        found = []
        for path in tracked_files():
            if allowed(path):
                continue
            try:
                text = (ROOT / path).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            found += [f"{path}:{n}" for n, l in enumerate(text.splitlines(), 1) if name.search(l)]
        self.assertEqual(found, [], "credit the project maintainer instead of naming a person")
        self.assertTrue(name.search("Grigor" " Avagyan"))

    def test_the_public_pattern_for_the_owners_deploy_flow(self):
        for bad in ("`bin/deploy --approval=telegram` (TKT-232, ADR-0016)", "Setup: `docs/runbooks/deploy.md`",
                    "`foreman.yml` covers the macOS tests", "the old `bin/deploy` cannot accept this"):
            self.assertTrue(OWNER_FLOW.search(bad), bad)
        self.assertFalse(OWNER_FLOW.search("Telegram notifications for business owners (TKT-231)"))

    def test_the_public_tree_does_not_describe_the_owners_deploy_flow(self):
        """QA of TKT-236: CHANGELOG.md described bin/deploy's Telegram approval; every such line needs an owner-local marker."""
        if not PUBLIC_TREE:
            raise unittest.SkipTest("checked in the export only")
        found = []
        for path in tracked_files():
            if path.startswith(OWNER_FLOW_EXEMPT[:2]) or path == OWNER_FLOW_EXEMPT[2]:
                continue
            try:
                text = (ROOT / path).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            found += [f"{path}:{n}: {l.strip()[:100]}" for n, l in enumerate(text.splitlines(), 1) if OWNER_FLOW.search(l)]
        self.assertEqual(found, [], "the owner's deploy or CI flow is described in the public tree (TKT-236)")

    def test_the_public_tree_holds_no_secret_address_or_home(self):
        if not PUBLIC_TREE:
            raise unittest.SkipTest("checked in the export only (the private tree may name its own machines)")
        found = []
        for path in tracked_files():
            try:
                text = (ROOT / path).read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            found += public_hits(path, text)
        self.assertEqual(found, [], "tokens, chat ids, addresses or home folders in the public tree (TKT-236)")


if __name__ == "__main__":
    unittest.main()
