"""docs/reference.md, "Files outside the data folder" (TKT-293): the list of every path Lesto reads or writes
outside its data folder, which README.md's security part points at. A public code scanner flags the read of
/etc/lesto/config.env; the answer is that list, so it must stay true:

  * every system path the packaged install's code names (lesto/service.py, lesto/setup.py, packaging/install.sh and
    uninstall.sh) is in the section;
  * server.py itself names no /etc path in code: it reads /etc/lesto/config.env only because LESTO_CONFIG_FILE says
    so, as the docs claim.
"""
import ast
import re
import sys
import unittest

from harness import ROOT

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from lesto import service, setup  # noqa: E402

REFERENCE = ROOT / "docs" / "reference.md"
README = ROOT / "README.md"
HEADING = "## Files outside the data folder"
SHELL_PATH = re.compile(r"^[A-Z_]+=(/[^\s$\"']+)$", re.MULTILINE)
NOT_FILES = {"/api/v1/health"}   # HEALTH_PATH: a URL path


def section():
    text = REFERENCE.read_text(encoding="utf-8")
    start = text.index(HEADING + "\n")
    end = text.index("\n## ", start + 1)
    return text[start:end]


def code_paths():
    """The absolute system paths the packaged install's code is written around."""
    paths = {service.CONFIG_FILE}
    for backend in (service.Systemd, service.Launchd):
        paths.add(f"{backend.default_dir}/{backend.file_name}")
        paths.add(backend.log_file.rsplit("/", 1)[0])
    for platform in ("linux", "darwin"):
        layout = setup.default_layout(platform)
        paths |= {str(layout.config), str(layout.backup), str(layout.password), str(layout.data_dir)}
    for script in ("install.sh", "uninstall.sh"):
        paths |= set(SHELL_PATH.findall((ROOT / "packaging" / script).read_text(encoding="utf-8")))
    return paths - NOT_FILES


class OutsidePathsDoc(unittest.TestCase):
    def test_the_scripts_are_scanned(self):
        """Not vacuous: the scan finds the installer's paths, and the flagged one."""
        paths = code_paths()
        for want in ("/etc/lesto/config.env", "/etc/lesto/db-password", "/etc/lesto/admin-token", "/opt/lesto",
                     "/var/lib/lesto", "/usr/local/bin/lesto", "/etc/os-release", "/run/lesto-install.lock",
                     "/Library/Application Support/Lesto", "/etc/systemd/system/lesto.service"):
            self.assertIn(want, paths)

    def test_every_system_path_in_the_code_is_documented(self):
        text = section()
        missing = sorted(p for p in code_paths() if p not in text and p.rsplit("/", 1)[-1] not in text)
        self.assertEqual(missing, [], f"add these to '{HEADING}' in docs/reference.md, with who reads or writes them")

    def test_the_section_names_the_settings_that_point_outside(self):
        text = section()
        for key in ("LESTO_CONFIG_FILE", "LESTO_DB_PASSWORD_FILE", "LESTO_TOKEN_FILE", "LESTO_MIRROR_DIR",
                    "LESTO_BACKUP_DIR", "LESTO_LOG_FILE", "LESTO_FACES_DIR", "LESTO_TELEGRAM_TOKEN_FILE"):
            self.assertIn(key, text)

    def test_the_server_names_no_etc_path_in_code(self):
        """server.py mentions /etc/lesto/config.env in docstrings only: the path comes from LESTO_CONFIG_FILE."""
        tree = ast.parse((ROOT / "server.py").read_text(encoding="utf-8"))
        docstrings = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                body = node.body
                if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
                    docstrings.add(id(body[0].value))
        found = [f"line {n.lineno}: {n.value[:60]!r}" for n in ast.walk(tree)
                 if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings
                 and re.search(r"(?<![\w.])/etc/", n.value)]
        self.assertEqual(found, [], "server.py must not open a fixed /etc path; docs/reference.md says it never does")

    def test_the_unit_files_are_what_point_the_server_at_it(self):
        self.assertIn(f"Environment=LESTO_CONFIG_FILE={service.CONFIG_FILE}", service.unit_text("1.0.0"))
        self.assertIn(f"<key>LESTO_CONFIG_FILE</key><string>{service.CONFIG_FILE}</string>", service.plist_text("1.0.0"))

    def test_the_readme_has_the_short_list(self):
        text = README.read_text(encoding="utf-8")
        self.assertIn("### What Lesto reads and writes outside its data folder", text)
        part = text[text.index("### What Lesto reads and writes outside its data folder"):]
        part = part[:part.index("\n## ")]
        for want in ("/etc/lesto/config.env", "/etc/lesto/db-password", "LESTO_CONFIG_FILE", "LESTO_DB_PASSWORD_FILE",
                     "0644", "0600", "docs/reference.md#files-outside-the-data-folder"):
            self.assertIn(want, part)


if __name__ == "__main__":
    unittest.main()
