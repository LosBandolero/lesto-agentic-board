"""README.md is also the PyPI project page (TKT-283), where a relative link or image leads nowhere.

So its links to the repository's files are absolute URLs of the public repository's main branch, written as
reference links whose label is the path in the tree (`[docs/mcp.md]`, `[Restarting][docs/operating.md#restarting]`).
These tests keep that true and keep the links honest: every one still names a file, and a heading, of this tree.
The built package's description is checked in test_packaging.py (WheelInstall).
"""
import re
import unittest

import doc_links
from harness import ROOT

README = ROOT / "README.md"
# The only pictures not served from the repository: the scanner's badge (TKT-293).
BADGE_IMAGES = "https://m8ven.ai/badge/"


class Scanner(unittest.TestCase):
    def test_finds_every_kind_of_target(self):
        text = ("[a](docs/a.md) ![b](img/b.png \"title\") [c](https://example.com/c) [d](#top) [e][k] <f@example.com>\n"
                "<img src=\"x.svg\"> <a href='y.html'>y</a> <source srcset=\"s.svg 2x, https://example.com/t.svg\">\n"
                "```\n[in a fence](fenced.md)\n```\nand `[code](inline.md)`\n\n"
                "[k]: docs/k.md\n[abs]: https://example.com/abs \"title\"\n")
        self.assertEqual(doc_links.relative_targets(text),
                         ["docs/a.md", "img/b.png", "docs/k.md", "x.svg", "y.html", "s.svg"])
        self.assertEqual(doc_links.definitions(text), {"k": "docs/k.md", "abs": "https://example.com/abs"})

    def test_what_counts_as_relative(self):
        for bad in ("docs/a.md", "/docs/a.md", "./a.md", "../a.md", "a.md#x", "", "//example.com/x", "VERSION",
                    "http:", "javascript:x", "file:///etc/passwd"):
            self.assertEqual(doc_links.relative_targets(f"[x]({bad})"), [bad], bad)
        for fine in ("https://example.com", "http://127.0.0.1:7777/x", "#remote-access", "mailto:a@example.com"):
            self.assertEqual(doc_links.relative_targets(f"[x]({fine})"), [], fine)

    def test_repo_path(self):
        self.assertEqual(doc_links.repo_path(doc_links.BLOB + "docs/mcp.md#tools"), ("docs/mcp.md", "tools"))
        self.assertEqual(doc_links.repo_path(doc_links.RAW + "docs/images/board.png"), ("docs/images/board.png", ""))
        self.assertIsNone(doc_links.repo_path("https://github.com/LosBandolero/lesto-agentic-board/issues"))
        self.assertIsNone(doc_links.repo_path("https://example.com/blob/main/x"))

    def test_anchors(self):
        text = "# Lesto\n## Or, as a package\n### 10. Telegram notifications (optional)\n## Twice\n## Twice\n```\n# no\n```\n"
        self.assertEqual(doc_links.anchors(text), {"lesto", "or-as-a-package", "10-telegram-notifications-optional",
                                                   "twice", "twice-1"})


class Readme(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = README.read_text(encoding="utf-8")
        cls.defs = doc_links.definitions(cls.text)

    def test_no_relative_link_or_image(self):
        self.assertEqual(doc_links.relative_targets(self.text), [],
                         "relative targets break on the PyPI page: link to " + doc_links.BLOB + "... instead")

    def test_it_links_into_the_repository(self):
        """Not vacuous: the README does point at its docs, its licence and its pictures."""
        paths = {doc_links.repo_path(t)[0] for t in doc_links.targets(self.text) if doc_links.repo_path(t)}
        for want in ("docs/mcp.md", "docs/operating.md", "docs/reference.md", "CHANGELOG.md", "SECURITY.md",
                     "LICENSE", "docs/images/board.png", "design/lesto-logo/pocket/mark.svg"):
            self.assertIn(want, paths)

    def test_repository_links_name_files_and_headings_of_this_tree(self):
        checked = 0
        for target in doc_links.targets(self.text):
            found = doc_links.repo_path(target)
            if not found:
                continue
            path, anchor = found
            with self.subTest(link=target):
                dest = (ROOT / path).resolve()
                self.assertIn(ROOT.resolve(), dest.parents, path)
                self.assertTrue(dest.is_file(), f"{path} is not a file of this tree")
                if anchor:
                    self.assertTrue(path.endswith(".md"), f"an anchor on {path}")
                    self.assertIn(anchor, doc_links.anchors(dest.read_text(encoding="utf-8")), f"no such heading in {path}")
                checked += 1
        self.assertGreater(checked, 20)

    def test_a_link_to_the_public_repository_is_to_a_file_on_main_or_a_known_page(self):
        """A link to another branch, a tag that does not exist yet, or a typo in the base would escape the check above."""
        base = f"https://github.com/{doc_links.PUBLIC_REPO}"
        for target in doc_links.targets(self.text):
            if doc_links.PUBLIC_REPO.lower() in target.lower() and not doc_links.repo_path(target):
                with self.subTest(link=target):
                    self.assertIn(target, (base, base + ".git", base + "/issues", base + "/issues/new/choose",
                                           base + "/releases", base + "/discussions/categories/q-a",
                                           base + "/security/advisories/new"))

    def test_images_are_raw_files(self):
        """github.com/.../blob/... is an HTML page, not a picture."""
        images = re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", doc_links.prose(self.text))
        images += [self.defs.get(label, label) for label in re.findall(r"!\[[^\]]*\]\[([^\]]+)\]", doc_links.prose(self.text))]
        images += re.findall(r"""<(?:img|source)\b[^>]*?\bsrc(?:set)?=["']([^"'\s]+)""", self.text)
        self.assertGreaterEqual(len(images), 3, images)
        badges = [url for url in images if url.startswith(BADGE_IMAGES)]
        self.assertEqual(len(badges), 1, "the M8ven Verified badge under the logo (the owner's, TKT-293)")
        for url in images:
            if url in badges:
                continue
            with self.subTest(image=url):
                self.assertTrue(url.startswith(doc_links.RAW), url)

    def test_the_badge_links_to_its_report(self):
        """The badge is the one picture served from outside the repository; it stays right under the logo."""
        m = re.search(r"</picture>\n\n\[!\[M8ven Verified\]\((\S+)\)\]\((\S+)\)\n\n\*\*A task board", self.text)
        self.assertTrue(m, "the badge line is missing or has moved")
        self.assertTrue(m.group(1).startswith(BADGE_IMAGES + "mcp/losbandolero-lesto-agentic-board-"), m.group(1))
        self.assertTrue(m.group(2).startswith("https://m8ven.ai/mcp/losbandolero-lesto-agentic-board-"), m.group(2))

    def test_a_definition_is_labelled_with_its_path(self):
        """`[docs/mcp.md]: .../blob/main/docs/mcp.md`: the label says where the link goes, so the source reads like
        the relative links it replaced and a wrong URL under a right label cannot hide."""
        self.assertGreater(len(self.defs), 20)
        for label, url in self.defs.items():
            with self.subTest(label=label):
                self.assertIn(url, (doc_links.BLOB + label, doc_links.RAW + label))

    def test_every_reference_is_defined_and_every_definition_used(self):
        """An undefined reference is not an error in Markdown: it shows as literal [text] and links nowhere."""
        body = doc_links.DEFINITION.sub("", doc_links.prose(self.text))
        used = set(re.findall(r"\]\[([^\]\n]+)\]", body))
        # the short form, [docs/mcp.md]: bracketed text that names a file is meant as a link
        for label in re.findall(r"(?<![\]!\w])\[([^\]\n]+)\](?![\[(:])", body):
            if label in self.defs or (ROOT / label.partition("#")[0]).is_file() or re.search(r"\.(md|json|png|svg)(#|$)", label):
                used.add(label)
        self.assertEqual(sorted(used - set(self.defs)), [], "references without a definition at the end of README.md")
        self.assertEqual(sorted(set(self.defs) - used), [], "definitions nothing refers to")

    def test_in_page_anchors_exist(self):
        own = doc_links.anchors(self.text)
        for target in doc_links.targets(self.text):
            if target.startswith("#"):
                with self.subTest(anchor=target):
                    self.assertIn(target[1:], own)


if __name__ == "__main__":
    unittest.main()
