"""Link targets of a Markdown text, for the README checks (TKT-283): the README is also the PyPI project page,
where a relative link or image leads nowhere. Stdlib only; used by test_readme_links.py and test_packaging.py.
"""
import re

PUBLIC_REPO = "LosBandolero/lesto-agentic-board"
BLOB = f"https://github.com/{PUBLIC_REPO}/blob/main/"
RAW = f"https://raw.githubusercontent.com/{PUBLIC_REPO}/main/"

INLINE = re.compile(r"\]\(\s*<?([^)\s>]*)>?(?:\s+\"[^\"]*\")?\s*\)")
DEFINITION = re.compile(r"(?m)^ {0,3}\[([^\]\n]+)\]:\s*<?(\S*?)>?(?:\s+\"[^\"]*\")?\s*$")
HTML_ATTR = re.compile(r"""\b(?:src|href|srcset|poster)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
ABSOLUTE = re.compile(r"(?:https?://[^\s/]+|mailto:\S+@\S+)", re.I)


def prose(text):
    """The text without fenced code blocks and inline code: what is there is not a link."""
    out, fence = [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        out.append("" if fence else re.sub(r"`[^`\n]*`", "``", line))
    return "\n".join(out)


def definitions(text):
    """{label: target} of the reference definitions (`[label]: target`)."""
    return {m.group(1): m.group(2) for m in DEFINITION.finditer(prose(text))}


def targets(text):
    """Every link and image target: inline `](target)`, reference definitions, and src/href/srcset of inline HTML."""
    body = prose(text)
    found = [m.group(1) for m in INLINE.finditer(body)]
    found += [m.group(2) for m in DEFINITION.finditer(body)]
    for m in HTML_ATTR.finditer(body):
        value = m.group(1) if m.group(1) is not None else m.group(2)
        # srcset: "url 2x, url2 3x"
        found += [part.split()[0] for part in value.split(",") if part.split()] or [""]
    return found


def relative_targets(text):
    """The targets a page outside the repository cannot follow: all but absolute URLs and in-page #anchors."""
    return [t for t in targets(text) if not (ABSOLUTE.match(t) or re.fullmatch(r"#[^\s#]+", t))]


def repo_path(url):
    """(path, anchor) in this repository for a URL of the public repository's main branch, or None."""
    for base in (BLOB, RAW, BLOB.replace("/blob/", "/tree/"), BLOB.replace("/blob/", "/raw/")):
        if url.startswith(base):
            path, _, anchor = url[len(base):].partition("#")
            return path.partition("?")[0], anchor
    return None


def anchors(text):
    """The heading anchors GitHub and PyPI make: lower case, punctuation dropped, spaces to hyphens, -1 for a repeat."""
    seen, fence = {}, False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else re.match(r" {0,3}#{1,6}\s+(.+?)\s*#*\s*$", line)
        if not m:
            continue
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", m.group(1))
        slug = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        n = seen.get(slug, 0)
        seen[slug] = n + 1
        seen.setdefault(f"{slug}-{n}" if n else slug, 1)
    return set(seen)
