"""lesto/layout.py (TKT-310): which installs may be a server, the check that root may run this interpreter, the
account and directories of a pip server, and the root-to-service-account switch of its data commands.

Everything runs against tests/layout_fakes.FakeMachine: a real tree in a temp dir that a fake lstat presents as
root's, with recorded (never executed) account tools, chown and setuid. Nothing here runs as root, creates an
account or touches /etc, /opt or /var; the real thing is tested in a Lima VM (TKT-298).
"""
import contextlib
import io
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from harness import ROOT
from layout_fakes import SERVICE_GID, SERVICE_UID, USER_UID, FakeMachine, layout

INSTALL_SH = ROOT / "packaging" / "install.sh"
WRAPPER = ROOT / "packaging" / "lesto"


class LayoutCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="lesto-layout-")
        self.addCleanup(shutil.rmtree, tmp, True)
        self.m = FakeMachine(tmp)
        self.prefix = str(self.m.prefix)

    def refused(self, call, *wants):
        with self.assertRaises(layout.Refused) as cm:
            call()
        text = str(cm.exception)
        for want in wants:
            self.assertIn(want, text)
        self.assertEqual(len(text.splitlines()), 1, text)
        return text

    def check_refused(self, *wants, **host):
        """check_root_safe refuses, says nothing was changed, and ran no tool, chown or switch."""
        text = self.refused(lambda: layout.check_root_safe(self.m.host(**host), self.m.paths), "refusing: ", *wants)
        self.assertTrue(text.endswith("Nothing was changed."), text)
        self.assertEqual(self.m.calls, [])
        return text


class Detect(LayoutCase):
    def test_kinds(self):
        self.assertEqual(layout.detect(self.m.host()), layout.Install("venv", self.prefix))
        for prefix in ("/opt/lesto", "/opt/lesto/python"):
            self.assertEqual(layout.detect(self.m.host(prefix=prefix, base_prefix=prefix)),
                             layout.Install("zip", "/opt/lesto"))
        # /opt/lesto-venv is not under /opt/lesto
        self.assertEqual(layout.detect(self.m.host(prefix="/opt/lesto-venv", realpath=str)).kind, "venv")
        self.assertEqual(layout.detect(self.m.host(checkout=True)).kind, "checkout")
        self.assertEqual(layout.detect(self.m.host(prefix="/usr", base_prefix="/usr")), layout.Install("other", "/usr"))

    def test_a_venv_is_named_by_its_real_path(self):
        link = self.m.tmp / "srv"
        link.symlink_to(self.m.prefix)
        self.assertEqual(layout.detect(self.m.host(prefix=str(link))).prefix, self.prefix)
        self.assertEqual(layout.Install("venv", self.prefix).python, f"{self.prefix}/bin/python3")

    def test_this_run_is_a_checkout(self):
        self.assertEqual(layout.detect(), layout.Install("checkout", str(ROOT)))

    def test_host_takes_only_what_it_knows(self):
        with self.assertRaises(TypeError):
            layout.Host(root="/tmp/fake")


class CheckAccepts(LayoutCase):
    def test_a_clean_venv_of_root_passes(self):
        self.assertEqual(layout.check_code(self.m.host()), self.prefix)
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, False))
        self.assertEqual(self.m.calls, [], "no account yet: the run test is skipped, nothing else is run")

    def test_the_service_account_is_tried_when_it_exists(self):
        self.m.add_account()
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, True))
        self.assertEqual(self.m.calls, [("run", ["python3", "-I", "-c", "import lesto, sqlalchemy, alembic"],
                                         {"user": SERVICE_UID, "group": SERVICE_GID})])

    def test_links_inside_the_venv_and_missing_search_path_entries_are_fine(self):
        (self.m.site / "dangling").symlink_to("nowhere")
        host = self.m.host(path=[str(self.m.stdlib), "/usr/lib/python311.zip", str(self.m.site)])
        self.assertEqual(layout.check_code(host), self.prefix)

    def test_a_venv_reached_through_a_link_of_root_passes_under_its_real_name(self):
        link = self.m.tmp / "srv"
        link.symlink_to(self.m.prefix)
        host = self.m.host(prefix=str(link), executable=str(link / "bin" / "python3"))
        self.assertEqual(layout.check_code(host), self.prefix)


class CheckRefuses(LayoutCase):
    """One case for every message of the design's section 7."""

    def test_not_a_virtual_environment(self):
        text = self.check_refused("which is not a virtual environment",
                                  "sudo python3 -m venv /opt/lesto-venv && sudo /opt/lesto-venv/bin/pip install lesto",
                                  prefix="/usr", base_prefix="/usr")
        self.assertIn("this lesto runs from /usr,", text)

    def test_a_checkout(self):
        self.check_refused("runs from a checkout", "bin/setup, then bin/install-service", checkout=True)

    def test_a_venv_of_another_user(self):
        self.m.own(self.m.prefix, recursive=True)
        text = self.check_refused(f"{self.prefix} is owned by uid {USER_UID} (alice), not root",
                                  "must not be changeable by another user", "a venv created with sudo",
                                  "pipx and pip --user installs under a home directory cannot be a service")
        self.assertIn(layout.DOC_POINTER, text)

    def test_an_owner_without_an_account(self):
        self.m.own(self.m.prefix, uid=4242)
        self.check_refused("is owned by uid 4242 (no such account), not root")

    def test_a_parent_another_user_owns(self):
        self.m.own(self.m.tmp / "opt")
        self.check_refused(f"{self.m.tmp}/opt (a parent of the install, {self.prefix}) is owned by uid {USER_UID}")

    def test_a_group_writable_parent(self):
        (self.m.tmp / "opt").chmod(0o775)
        self.check_refused(f"{self.m.tmp}/opt (a parent of the install, {self.prefix}) is writable by group "
                           f"(mode 0775). Fix: sudo chmod go-w {self.m.tmp}/opt, then run this again.")

    def test_a_sticky_bit_excuses_nothing(self):
        (self.m.tmp / "opt").chmod(0o1777)
        self.check_refused("is writable by group and others (mode 1777)")

    def test_a_world_writable_prefix(self):
        self.m.prefix.chmod(0o757)
        self.check_refused(f"refusing: {self.prefix} is writable by others (mode 0757). Fix: sudo chmod go-w "
                           f"{self.prefix}, then run this again.")

    def test_a_world_writable_file_in_the_tree(self):
        target = self.m.site / "lesto" / "cli.py"
        target.chmod(0o646)
        self.check_refused(f"refusing: 1 file under {self.prefix} is not owned by root or is writable by others, "
                           f"for example {target}. Was pip run as another user? Fix: sudo chown -R root:root "
                           f"{self.prefix} && sudo chmod -R go-w {self.prefix}.")

    def test_files_pip_wrote_as_another_user_five_are_named(self):
        extra = self.m.site / "extra"
        extra.mkdir()
        for n in range(7):
            (extra / f"m{n}.py").write_text("")
        self.m.own(extra, recursive=True)
        text = self.check_refused(f"refusing: 8 files under {self.prefix} are not owned by root or are writable by "
                                  "others, for example ")
        named = re.search(r"for example (.*)\. Was pip run", text).group(1).split(", ")
        self.assertEqual(named, [str(extra)] + [str(extra / f"m{n}.py") for n in range(4)])

    def test_a_group_writable_directory_in_the_tree(self):
        (self.m.site / "lesto").chmod(0o775)
        self.check_refused(f"1 file under {self.prefix}", str(self.m.site / "lesto"))

    def test_a_link_in_the_tree_that_leads_to_a_users_folder(self):
        (self.m.home / "plugin").mkdir()
        self.m.own(self.m.home, recursive=True)
        (self.m.site / "plugin").symlink_to(self.m.home / "plugin")
        self.check_refused(f"1 file under {self.prefix}", str(self.m.site / "plugin"))

    def test_a_link_in_the_tree_that_another_user_made(self):
        (self.m.site / "extra").symlink_to("lesto")
        self.m.own(self.m.site / "extra")
        self.check_refused(f"1 file under {self.prefix}", str(self.m.site / "extra"))

    def test_system_site_packages(self):
        cfg = self.m.prefix / "pyvenv.cfg"
        for text in ("include-system-site-packages = true\n", "home = /usr/bin\n", None):
            with self.subTest(pyvenv=text):
                cfg.unlink(missing_ok=True)
                if text is not None:
                    cfg.write_text(text)
                self.check_refused("also uses the system's packages", "include-system-site-packages = false",
                                   f"{cfg}")

    def test_a_writable_entry_of_the_search_path(self):
        extra = self.m.tmp / "srv" / "plugins"
        extra.mkdir(parents=True)
        extra.chmod(0o777)
        host = self.m.host()
        host.path.append(str(extra))
        self.refused(lambda: layout.check_root_safe(host, self.m.paths),
                     f"refusing: {extra} is on Python's search path, writable by group and others (mode 0777)",
                     "without PYTHONPATH and without sudo -E", "Nothing was changed.")

    def test_pythonpath_into_a_home_directory(self):
        self.m.own(self.m.home)
        code = self.m.home / "code"
        host = self.m.host()
        host.path.insert(0, str(code))      # it need not exist yet: its parent is alice's
        self.refused(lambda: layout.check_root_safe(host, self.m.paths),
                     f"refusing: {code} is on Python's search path, owned by uid {USER_UID} (alice), not root "
                     f"(through {self.m.home})")

    def test_the_current_directory_on_the_search_path(self):
        self.m.own(self.m.home)
        host = self.m.host(getcwd=lambda: str(self.m.home))
        host.path.insert(0, "")
        self.refused(lambda: layout.check_root_safe(host, self.m.paths),
                     "is on Python's search path, owned by uid 1000 (alice)")

    def test_a_base_interpreter_in_a_home_directory(self):
        # what pyenv or uv leaves: the venv is root's, its python3 links into a user's folder
        pyenv = self.m.home / ".pyenv" / "versions" / "3.12" / "bin"
        pyenv.mkdir(parents=True)
        (pyenv / "python3.12").write_text("")
        self.m.own(self.m.home, recursive=True)
        link = self.m.prefix / "bin" / "python3"
        link.unlink()
        link.symlink_to(pyenv / "python3.12")
        self.check_refused(f"{self.m.home} (a parent of the interpreter, {link}) is owned by uid {USER_UID} (alice)")

    def test_a_base_prefix_in_a_home_directory(self):
        self.m.own(self.m.home)
        self.check_refused(f"is owned by uid {USER_UID}", "the Python this venv was made from",
                           base_prefix=str(self.m.home / "python"))

    def test_a_link_on_the_way_that_a_user_can_retarget(self):
        # python3 -> ~alice/py -> /usr/bin/python3.11: the end is root's, the hop in between is not
        hop = self.m.home / "py"
        hop.symlink_to(self.m.base / "bin" / "python3.11")
        self.m.own(self.m.home)
        link = self.m.prefix / "bin" / "python3"
        link.unlink()
        link.symlink_to(hop)
        self.check_refused(f"{self.m.home} (a parent of the interpreter, {link}) is owned by uid {USER_UID}")

    def test_a_venv_without_its_python(self):
        (self.m.prefix / "bin" / "python3").unlink()
        self.check_refused("there is no", "is incomplete")

    def test_this_package_loaded_from_outside_the_venv(self):
        self.check_refused(f"this lesto is loaded from {self.m.tmp}/srv/lesto, outside the virtual environment "
                           f"{self.prefix}", package=str(self.m.tmp / "srv" / "lesto"))

    def test_a_path_a_unit_file_cannot_carry(self):
        for name in ("lesto venv", "lesto%venv", "lesto$venv", "lesto\nExecStartPre=x"):
            with self.subTest(name=name):
                odd = self.m.tmp / "opt" / name
                shutil.copytree(self.m.prefix, odd, symlinks=True)
                self.refused(lambda: layout.check_root_safe(
                    self.m.host(prefix=str(odd), executable=str(odd / "bin" / "python3"),
                                package=str(odd / "lib" / "python3.11" / "site-packages" / "lesto")), self.m.paths),
                    "has a character a systemd unit cannot carry safely", "/opt/lesto-venv")
                self.assertEqual(self.m.calls, [])

    def test_the_service_account_cannot_run_it(self):
        self.m.add_account()
        self.m.import_result = (1, "Traceback ...\nPermissionError: [Errno 13] Permission denied: 'pyvenv.cfg'\n")
        text = self.refused(lambda: layout.check_root_safe(self.m.host(), self.m.paths),
                            f"refusing: the account 'lesto' cannot run {self.prefix}/bin/python3 (PermissionError: "
                            "[Errno 13] Permission denied: 'pyvenv.cfg'). Is the venv unreadable by others (root's "
                            f"umask)? Fix: sudo chmod -R go+rX {self.prefix}.")
        self.assertTrue(text.endswith("Nothing was changed."))
        self.assertEqual(len(self.m.calls), 1)

    def test_what_cannot_be_examined_is_refused(self):
        self.m.lstat_error = PermissionError(13, "Permission denied")
        self.check_refused("could not be examined")
        with self.assertRaises(OSError):     # the read-only part tells its caller, who is not root
            layout.check_code(self.m.host())

    def test_the_code_checks_come_before_the_account_is_tried(self):
        self.m.add_account()
        self.m.own(self.m.prefix, recursive=True)
        self.check_refused("is owned by uid")     # check_refused asserts that nothing ran


class ServiceAccountCanRead(LayoutCase):
    """TKT-334: a later `pip install` from a root shell with umask 077 leaves a package (psycopg) that the service
    account cannot read. The import test of check 5 does not load it, and the server then blamed the driver's
    version. The check now refuses any file or directory of the venv the account cannot read."""

    def setUp(self):
        super().setUp()
        self.m.add_account()
        self.pkg = self.m.site / "psycopg"
        self.pkg.mkdir()
        self.pkg.chmod(0o755)       # explicit modes: this process's umask may be 077 by now
        for name in ("__init__.py", "version.py"):
            (self.pkg / name).write_text("")
            (self.pkg / name).chmod(0o644)
        self.addCleanup(lambda: [os.chmod(folder, 0o755) for folder, _d, _f in os.walk(self.m.tmp)])

    def unreadable(self, *paths, count=None):
        del self.m.calls[:]
        text = self.check_refused(     # asserts "Nothing was changed." and that nothing ran: no import test
            f"refusing: the account 'lesto' cannot read {count or len(paths)} file", f"under {self.prefix}, for example "
            f"{', '.join(str(p) for p in paths)}. ", "Was pip run by root with umask 077?",
            f"Fix: sudo chmod -R go+rX {self.prefix}. Nothing was changed.")
        return text

    def test_a_readable_venv_passes_and_the_import_test_runs(self):
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, True))
        self.assertEqual(len(self.m.calls), 1)

    def test_an_unreadable_file(self):
        for mode in (0o600, 0o640, 0o400, 0o000):
            with self.subTest(mode=oct(mode)):
                (self.pkg / "version.py").chmod(mode)
                text = self.unreadable(self.pkg / "version.py")
                self.assertIn("cannot read 1 file or directory under", text)
                self.assertNotIn("import", text)     # QA: the file may be one the server never imports

    def test_an_unreadable_directory_is_named_once_not_with_everything_in_it(self):
        (self.pkg / "version.py").chmod(0o600)
        (self.pkg / "pq").mkdir(mode=0o700)
        for mode in (0o700, 0o750, 0o744, 0o751):     # listing and entering both: r and x
            with self.subTest(mode=oct(mode)):
                self.pkg.chmod(mode)
                self.unreadable(self.pkg)

    def test_five_are_named_and_all_are_counted(self):
        names = [self.m.site / f"mod{i}.py" for i in range(7)]
        for path in names:
            path.write_text("")
            path.chmod(0o600)
        text = self.unreadable(*names[:5], count=7)
        self.assertIn("cannot read 7 files or directories under", text)
        self.assertNotIn("mod5.py", text)

    def test_the_accounts_group_can_be_what_lets_it_read(self):
        (self.pkg / "version.py").chmod(0o640)
        self.pkg.chmod(0o750)
        self.m.group_of.update({str(self.pkg): SERVICE_GID, str(self.pkg / "version.py"): SERVICE_GID})
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, True))
        # the kernel asks one class only: a group member is not helped by the others' bits
        (self.pkg / "version.py").chmod(0o604)
        self.unreadable(self.pkg / "version.py")
        # a supplementary group counts; a group the account is not in does not
        (self.pkg / "version.py").chmod(0o640)
        self.m.group_of.update({str(self.pkg): 50, str(self.pkg / "version.py"): 50})
        self.unreadable(self.pkg)
        host = self.m.host(getgrouplist=lambda name, gid: [gid, 50])
        self.assertEqual(layout.check_root_safe(host, self.m.paths), (self.prefix, True))

    def test_bytecode_folders_are_not_asked_for(self):
        """Root's own `sudo lesto ...` under umask 077 writes __pycache__ 0700; Python then reads the source."""
        cache = self.pkg / "__pycache__"
        cache.mkdir()
        (cache / "version.cpython-311.pyc").write_text("")
        (cache / "version.cpython-311.pyc").chmod(0o600)
        cache.chmod(0o700)
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, True))

    def test_links_are_not_followed_out_of_the_venv(self):
        outside = self.m.tmp / "srv" / "shared"
        outside.mkdir(parents=True)
        (outside / "secret.py").write_text("")
        (outside / "secret.py").chmod(0o600)
        outside.chmod(0o700)
        (self.m.site / "shared").symlink_to(outside)
        (self.m.site / "one.py").symlink_to(outside / "secret.py")
        listed = []
        host = self.m.host(listdir=lambda path: listed.append(str(path)) or os.listdir(path))
        self.assertEqual(layout.check_root_safe(host, self.m.paths), (self.prefix, True))
        self.assertTrue(listed)
        self.assertEqual([p for p in listed if not layout._under(p, self.prefix)], [], "the walk left the venv")

    def test_one_walk_and_only_lstat(self):
        """The read clause is part of the walk that checks owners; nothing is opened or stat()ed through a link."""
        walked = []
        host = self.m.host(listdir=lambda path: walked.append(str(path)) or os.listdir(path))
        with mock.patch("builtins.open", side_effect=AssertionError("opened a file")), \
                mock.patch("os.stat", side_effect=AssertionError("followed a link")):
            layout.check_root_safe(host, self.m.paths)
        self.assertEqual(len(walked), len(set(walked)), "a directory was listed twice")

    def test_ownership_is_judged_first_so_the_modes_read_are_roots_own(self):
        """An entry another user owns is refused as that, before anything is said about reading."""
        (self.pkg / "version.py").chmod(0o600)
        self.m.own(self.pkg / "__init__.py")
        text = self.check_refused("not owned by root", str(self.pkg / "__init__.py"))
        self.assertNotIn("cannot read", text)

    def test_without_the_account_nothing_is_asked_and_any_user_can_still_run_the_code_check(self):
        (self.pkg / "version.py").chmod(0o600)
        self.assertEqual(layout.check_code(self.m.host()), self.prefix)
        del self.m.accounts["lesto"]
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, False))
        self.assertEqual(self.m.calls, [])

    def test_an_account_made_by_this_run_is_asked_before_anything_is_installed(self):
        (self.pkg / "version.py").chmod(0o600)
        del self.m.accounts["lesto"], self.m.groups["lesto"]
        text = self.refused(lambda: layout.make_ready(self.m.host(), self.m.paths), "cannot read 1 file",
                            f"sudo chmod -R go+rX {self.prefix}.",
                            "The account and the directories above were created; nothing else was changed.")
        self.assertNotIn("Nothing was changed.", text)
        self.assertNotIn("python3", [c[1][0] for c in self.m.calls if c[0] == "run"], "the import test did not run")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs mkfifo")
    def test_only_regular_files_and_directories_are_asked(self):
        """A FIFO or a socket has no content to import; its mode says nothing about the service."""
        fifo = self.m.site / "queue"
        os.mkfifo(fifo, 0o600)
        os.chmod(fifo, 0o000)
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths), (self.prefix, True))

    def test_when_the_groups_cannot_be_listed_the_primary_group_still_counts(self):
        def no_list(name, gid):
            raise OSError("no group database")

        (self.pkg / "version.py").chmod(0o640)
        self.m.group_of[str(self.pkg / "version.py")] = SERVICE_GID
        for getgrouplist in (no_list, None):        # None: a platform without os.getgrouplist (TypeError)
            with self.subTest(getgrouplist=getgrouplist):
                host = self.m.host(getgrouplist=getgrouplist)
                self.assertEqual(layout._reader(host, self.m.paths, self.m.accounts["lesto"]),
                                 (SERVICE_UID, frozenset({SERVICE_GID})))
        self.assertEqual(layout._tree_offenders(self.m.host(getgrouplist=no_list), self.prefix,
                                                (SERVICE_UID, frozenset({SERVICE_GID})))[1], [])
        self.m.group_of[str(self.pkg / "version.py")] = 50
        self.assertEqual(layout._tree_offenders(self.m.host(getgrouplist=no_list), self.prefix,
                                                layout._reader(self.m.host(getgrouplist=no_list), self.m.paths,
                                                               self.m.accounts["lesto"]))[1],
                         [str(self.pkg / "version.py")])

    def test_only_what_makes_the_service_asks_it(self):
        """The architect's review: `readable=False` (the data commands' switch, service start|restart|stop|
        uninstall, the first-admin step) collects nothing and refuses nothing; the import test still runs."""
        (self.pkg / "version.py").chmod(0o600)
        self.pkg.chmod(0o700)
        self.assertEqual(layout.check_root_safe(self.m.host(), self.m.paths, readable=False), (self.prefix, True))
        self.assertEqual([c[1][0] for c in self.m.calls], ["python3"])
        self.assertEqual(layout.make_ready(self.m.host(), self.m.paths, create=False), self.prefix)
        self.assertEqual(layout.guard_root(self.m.host(), self.m.paths, create=False), self.prefix)
        for call in (lambda: layout.make_ready(self.m.host(), self.m.paths),
                     lambda: layout.guard_root(self.m.host(), self.m.paths),
                     lambda: layout.guard_root(self.m.host(), self.m.paths, create=False, readable=True)):
            self.refused(call, "cannot read 1 file or directory")
        self.m.import_result = (1, "ImportError: no module named sqlalchemy")
        self.refused(lambda: layout.check_root_safe(self.m.host(), self.m.paths, readable=False), "cannot run")

    def test_a_restore_or_a_snapshot_by_root_switches_all_the_same(self):
        (self.pkg / "version.py").chmod(0o600)
        os.makedirs(self.m.paths.data_dir)
        for argv in (["restore", "/var/lib/lesto/backups/x.db"], ["snapshot"], ["db", "current"], ["user", "ls"],
                     ["token", "ls", "--local"]):
            with self.subTest(argv=argv):
                del self.m.calls[:]
                self.m.dropped = False
                layout.reexec_as_service_account(argv, self.m.host(), self.m.paths)
                execs = [c for c in self.m.calls if c[0] == "execve"]
                self.assertEqual(len(execs), 1, self.m.calls)
                self.assertEqual(execs[0][2], [f"{self.prefix}/bin/python3", "-I", "-m", "lesto", *argv])

    def test_a_service_account_that_owns_nothing_reads_by_the_others_bits_and_root_reads_all(self):
        closed = SimpleNamespace(st_mode=stat.S_IFREG | 0o600, st_uid=0, st_gid=0)
        self.assertFalse(layout._can_read(closed, (SERVICE_UID, frozenset({SERVICE_GID}))))
        self.assertTrue(layout._can_read(closed, (0, frozenset({0}))))


class Resolve(LayoutCase):
    def test_every_step_is_tested_and_the_real_path_returned(self):
        seen = []
        host = self.m.host(lstat=lambda p: (seen.append(str(p)), self.m.lstat(p))[1])
        real, fault = layout.resolve(host, str(self.m.prefix / "bin" / "python"))
        self.assertEqual((real, fault), (str(self.m.base / "bin" / "python3.11"), None))
        for step in ("/", str(self.m.tmp), self.prefix, f"{self.prefix}/bin", f"{self.prefix}/bin/python",
                     f"{self.prefix}/bin/python3", str(self.m.base), str(self.m.base / "bin")):
            self.assertIn(step, seen)

    def test_dot_dot_and_relative_targets(self):
        real, fault = layout.resolve(self.m.host(), f"{self.prefix}/bin/../lib64/python3.11")
        self.assertEqual((real, fault), (f"{self.prefix}/lib/python3.11", None))

    def test_missing(self):
        with self.assertRaises(FileNotFoundError):
            layout.resolve(self.m.host(), f"{self.prefix}/nope/x")
        self.assertEqual(layout.resolve(self.m.host(), f"{self.prefix}/nope/x", missing_ok=True),
                         (f"{self.prefix}/nope/x", None))
        with self.assertRaises(ValueError):
            layout.resolve(self.m.host(), "relative/path")

    def test_a_loop_of_links_ends(self):
        (self.m.tmp / "a").symlink_to("b")
        (self.m.tmp / "b").symlink_to("a")
        with self.assertRaises(OSError):
            layout.resolve(self.m.host(), str(self.m.tmp / "a"))

    def test_a_root_directory_that_is_not_roots(self):
        host = self.m.host(lstat=lambda p: SimpleNamespace(st_mode=0o040777, st_uid=0))
        self.assertEqual(layout.resolve(host, self.prefix)[1].path, "/")


class Prepare(LayoutCase):
    USERADD = ["useradd", "--system", "--gid", "lesto", "--home-dir", None, "--no-create-home", "--shell",
               "/usr/sbin/nologin", "--comment", "Lesto ticket tracker", "lesto"]

    def useradd(self):
        return [self.m.paths.data_dir if a is None else a for a in self.USERADD]

    def modes(self):
        p = self.m.paths
        return {name: oct(os.stat(path).st_mode & 0o7777)
                for name, path in (("conf", p.conf_dir), ("data", p.data_dir), ("log", p.log_dir),
                                   ("file", p.log_file))}

    def test_a_fresh_machine_gets_exactly_this_and_a_second_run_nothing(self):
        p = self.m.paths
        made = layout.prepare(self.m.host(), p)
        self.assertEqual(self.m.calls, [
            ("run", ["groupadd", "--system", "lesto"], {}),
            ("run", self.useradd(), {}),
            ("fchown", SERVICE_UID, SERVICE_GID),       # the data directory
            ("fchown", SERVICE_UID, SERVICE_GID),       # the log directory
            ("fchown", SERVICE_UID, SERVICE_GID),       # server.log
        ])
        self.assertEqual(self.modes(), {"conf": "0o755", "data": "0o750", "log": "0o750", "file": "0o640"})
        self.assertEqual(os.path.getsize(p.log_file), 0)
        self.assertEqual(made, self.m.said)
        self.assertEqual(made, ["created the group lesto",
                                f"created the account lesto (system, no login, home {p.data_dir})",
                                f"created {p.conf_dir} (0755 root:root)", f"created {p.data_dir} (0750 lesto:lesto)",
                                f"created {p.log_dir} (0750 lesto:lesto)", f"created {p.log_file} (0640 lesto:lesto)"])
        del self.m.calls[:], self.m.said[:]
        self.assertEqual(layout.prepare(self.m.host(), p), [])
        self.assertEqual((self.m.calls, self.m.said), ([], []), "idempotent: no tool, no chown, no line")

    def test_an_existing_account_is_never_touched(self):
        self.m.add_account(uid=501, gid=502)
        layout.prepare(self.m.host(), self.m.paths)
        self.assertEqual([c for c in self.m.calls if c[0] == "run"], [])
        self.assertEqual({c for c in self.m.calls if c[0] == "fchown"}, {("fchown", 501, 502)})

    def test_an_existing_log_keeps_its_content_and_a_wrong_mode_is_put_right(self):
        p = self.m.paths
        layout.prepare(self.m.host(), p)
        Path(p.log_file).write_text("yesterday\n")
        os.chmod(p.data_dir, 0o755)
        del self.m.said[:]
        self.assertEqual(layout.prepare(self.m.host(), p), [f"set {p.data_dir} (0750 lesto:lesto)"])
        self.assertEqual(Path(p.log_file).read_text(), "yesterday\n")
        self.assertEqual(self.modes()["data"], "0o750")

    def test_root_never_writes_through_a_link_the_service_account_left(self):
        # the log directory is the service account's: a dangling server.log -> somewhere must not be created
        p = self.m.paths
        os.makedirs(p.log_dir)
        victim = self.m.tmp / "etc" / "cron-job"
        os.symlink(victim, p.log_file)
        layout.prepare(self.m.host(), p)
        self.assertFalse(victim.exists())
        self.assertTrue(os.path.islink(p.log_file))
        self.assertNotIn(f"created {p.log_file} (0640 lesto:lesto)", self.m.said)

    def test_a_database_file_of_roots_is_refused_and_never_chowned(self):
        # TKT-214's shape: root ran a lesto command with LESTO_DATA_DIR=/var/lib/lesto before the service existed
        p = self.m.paths
        layout.prepare(self.m.host(), p)
        del self.m.calls[:], self.m.said[:]
        for name in ("lesto.db", "lesto.db-wal", "lesto.db-shm", "lesto.lock"):
            Path(p.data_dir, name).write_text("")
        self.assertEqual(layout.prepare(self.m.host(), p), [], "the service's own files pass")
        self.m.own(Path(p.data_dir) / "lesto.db", uid=0)
        text = self.refused(lambda: layout.prepare(self.m.host(), p),
                            f"refusing: 1 file in the data or log directory does not belong to the account 'lesto', "
                            f"for example {p.data_dir}/lesto.db.",
                            f"Fix: sudo chown -R lesto:lesto {p.data_dir} {p.log_dir}, then run this again.")
        self.assertTrue(text.endswith("Nothing was changed."))
        self.assertEqual(self.m.calls, [], "nothing is chowned for the operator")

    def test_one_level_into_the_snapshot_and_log_folders_and_no_deeper(self):
        p = self.m.paths
        layout.prepare(self.m.host(), p)
        del self.m.calls[:]
        deep = Path(p.data_dir, "backups", "old", "deeper")
        deep.mkdir(parents=True)
        Path(p.data_dir, "backups", "lesto-1.db").write_text("")
        Path(p.data_dir, "exports").mkdir()
        Path(p.data_dir, "exports", "x.json").write_text("")
        self.m.own(deep, uid=0)                                     # two levels down: not looked at
        self.m.own(Path(p.data_dir, "exports", "x.json"), uid=0)    # not a folder the walk enters
        self.assertEqual(layout.prepare(self.m.host(), p), [])
        self.m.own(Path(p.data_dir, "backups", "lesto-1.db"), uid=USER_UID)
        self.m.own(Path(p.log_dir, "server.log"), uid=0)
        text = self.refused(lambda: layout.prepare(self.m.host(), p), "refusing: 2 files in the data or log directory do")
        self.assertIn(f"{p.data_dir}/backups/lesto-1.db, {p.log_dir}/server.log", text)

    def test_a_refusal_after_a_directory_was_put_right_says_so(self):
        p = self.m.paths
        layout.prepare(self.m.host(), p)
        Path(p.data_dir, "lesto.db").write_text("")
        self.m.own(Path(p.data_dir) / "lesto.db", uid=0)
        os.chmod(p.data_dir, 0o755)
        text = self.refused(lambda: layout.prepare(self.m.host(), p), "does not belong to the account")
        self.assertNotIn("Nothing was changed.", text)
        self.assertIn("nothing else was changed", text)

    def test_refused_before_the_first_change(self):
        cases = {"not Linux": (dict(platform="darwin"), "supported on Linux with systemd only"),
                 "no useradd": (dict(which={"groupadd": "/usr/sbin/groupadd"}.get), "useradd was not found")}
        for name, (over, want) in cases.items():
            with self.subTest(name):
                self.refused(lambda: layout.prepare(self.m.host(**over), self.m.paths), "refusing: ", want,
                             "Nothing was changed.")
                self.assertEqual((self.m.calls, self.m.said), ([], []))
                self.assertFalse(os.path.exists(self.m.paths.conf_dir))

    def test_an_account_without_its_group_is_refused(self):
        self.m.add_account()
        del self.m.groups["lesto"]
        self.refused(lambda: layout.prepare(self.m.host(), self.m.paths), "the group 'lesto' does not")
        self.assertEqual(self.m.calls, [])

    def test_a_failing_tool_is_an_error_and_nothing_follows(self):
        self.m.tool_exit["useradd"] = 9
        with self.assertRaises(layout.Failed) as cm:
            layout.prepare(self.m.host(), self.m.paths)
        self.assertIn("useradd", str(cm.exception))
        self.assertIn("failed (exit 9)", str(cm.exception))
        self.assertEqual([c[0] for c in self.m.calls], ["run", "run"])
        self.assertFalse(os.path.exists(self.m.paths.data_dir))

    def test_the_tools_are_looked_for_in_the_system_path_only(self):
        self.assertEqual(layout.SYSTEM_PATH, "/usr/sbin:/usr/bin:/sbin:/bin")
        self.assertIsNone(layout.Host().which("lesto-no-such-tool-tkt310"))

    def test_the_same_names_and_modes_as_install_sh(self):
        """install.sh keeps its shell version of these steps; this is what holds the two together."""
        sh = INSTALL_SH.read_text()
        p = layout.PATHS
        for line in (f"SERVICE_USER={p.user} ", f"CONF_DIR={p.conf_dir}\n", f"DATA_DIR={p.data_dir}\n",
                     f"LOG_DIR={p.log_dir}\n", f"CONFIG={p.config}\n",
                     'groupadd --system "$SERVICE_USER"',
                     'useradd --system --gid "$SERVICE_USER" --home-dir "$DATA_DIR" --no-create-home --shell "$nologin"',
                     f'--comment "{p.comment}" "$SERVICE_USER"',
                     f'chmod {p.conf_mode:04o} "$CONF_DIR" && chown root:"$(root_group)" "$CONF_DIR"',
                     f'chmod {p.data_mode:04o} "$DATA_DIR" "$LOG_DIR" && chown "$SERVICE_USER:$grp" "$DATA_DIR" "$LOG_DIR"',
                     # TKT-313: install.sh creates the log as prepare() does, never by name through a link
                     "os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=dfd)",
                     "os.fchmod(fd, 0o640)", "os.fchown(fd, owner.st_uid, owner.st_gid)",
                     'service_group() { echo "$SERVICE_USER"; }', "/usr/sbin/nologin", "nologin=/sbin/nologin",
                     "MARKER_TEXT='lesto packaged install:'"):
            self.assertIn(line, sh)
        self.assertEqual((p.group, p.log_mode, p.log_file), (p.user, 0o666 & ~0o027, f"{p.log_dir}/server.log"))


class MakeReady(LayoutCase):
    def test_check_then_prepare_then_the_account_is_tried(self):
        self.assertEqual(layout.make_ready(self.m.host(), self.m.paths), self.prefix)
        kinds = [c[1][0] if c[0] == "run" else c[0] for c in self.m.calls]
        self.assertEqual(kinds, ["groupadd", "useradd", "fchown", "fchown", "fchown", "python3"])
        del self.m.calls[:]
        self.assertEqual(layout.make_ready(self.m.host(), self.m.paths), self.prefix)
        self.assertEqual([c[1][0] for c in self.m.calls], ["python3"], "second run: the account is tried once")

    def test_an_unsafe_venv_creates_nothing(self):
        self.m.own(self.m.prefix, recursive=True)
        self.refused(lambda: layout.make_ready(self.m.host(), self.m.paths), "is owned by uid")
        self.assertEqual(self.m.calls, [])
        self.assertFalse(os.path.exists(self.m.paths.conf_dir))

    def test_a_venv_the_new_account_cannot_read_says_what_was_made(self):
        self.m.import_result = (1, "PermissionError: denied")
        text = self.refused(lambda: layout.make_ready(self.m.host(), self.m.paths), "cannot run",
                            "The account and the directories above were created; nothing else was changed.")
        self.assertNotIn("Nothing was changed.", text)

    def test_a_command_link_that_is_not_this_venvs_is_named(self):
        link = Path(self.m.paths.command_link)
        link.parent.mkdir(parents=True)
        self.assertIsNone(layout.link_warning(self.m.host(), self.prefix, self.m.paths))     # no link: the guide's
        link.symlink_to(self.m.prefix / "bin" / "lesto")                                     # next step makes it
        layout.make_ready(self.m.host(), self.m.paths)
        self.assertFalse([line for line in self.m.said if line.startswith("warning")])
        link.unlink()
        other = self.m.home / "lesto"
        other.write_text("")
        link.symlink_to(other)
        del self.m.said[:]
        layout.make_ready(self.m.host(), self.m.paths)
        self.assertEqual([line for line in self.m.said if line.startswith("warning")],
                         [f"warning: {link} leads to {other}, not to {self.prefix}/bin/lesto: `sudo lesto` runs "
                          f"another lesto than this one. To point it here: sudo ln -sfn {self.prefix}/bin/lesto {link}"
                          ". Never run `sudo python3 -m lesto` (or any `sudo python`) from a directory others can "
                          "write: Python imports a lesto/ folder found there, as root, before any check. Use `sudo "
                          "lesto`."])
        del self.m.said[:]
        layout.make_ready(self.m.host(), self.m.paths, create=False)
        self.assertEqual(self.m.said, [], "the check alone says nothing")

    def test_the_check_alone_creates_nothing(self):
        self.assertEqual(layout.make_ready(self.m.host(), self.m.paths, create=False), self.prefix)
        self.assertEqual(self.m.calls, [])
        self.assertFalse(os.path.exists(self.m.paths.conf_dir))

    def test_not_linux(self):
        self.refused(lambda: layout.make_ready(self.m.host(platform="darwin"), self.m.paths),
                     "supported on Linux with systemd only")
        self.assertEqual(self.m.calls, [])

    def test_guard_root_leaves_the_zip_alone_and_checks_everything_else(self):
        zip_host = self.m.host(prefix="/opt/lesto/python", base_prefix="/opt/lesto/python",
                               lstat=lambda p: self.fail("the zip's tree is install.sh's: not examined"))
        self.assertIsNone(layout.guard_root(zip_host, self.m.paths))
        self.assertEqual(layout.guard_root(self.m.host(), self.m.paths, create=False), self.prefix)
        self.assertEqual(self.m.calls, [])
        self.refused(lambda: layout.guard_root(self.m.host(prefix="/usr", base_prefix="/usr"), self.m.paths),
                     "not a virtual environment")
        self.refused(lambda: layout.guard_root(self.m.host(checkout=True), self.m.paths), "from a checkout")


class Switch(LayoutCase):
    """reexec_as_service_account: packaging/lesto's switch, for a venv."""

    ARGV = ["user", "add", "ada", "--admin", "--local"]

    def setUp(self):
        super().setUp()
        self.m.add_account()
        os.makedirs(self.m.paths.data_dir)
        self.m.environ.update(PATH="/usr/bin", LESTO_DATA_DIR="/somewhere/else", LESTO_TOKEN="t",
                              LESTO_DB="/root/stray.db", BATON_PORT="7000", TICKETING_DB="/x.db", LANG="C")

    def switch(self, argv=None, **host):
        return layout.reexec_as_service_account(list(argv or self.ARGV), self.m.host(**host), self.m.paths)

    def test_root_becomes_the_service_account_with_the_packaged_paths(self):
        self.switch()
        p, python = self.m.paths, f"{self.prefix}/bin/python3"
        # the check; then out of root's directory and files BEFORE the drop; the drop; proof that it held; exec
        self.assertEqual([c[0] for c in self.m.calls], ["run", "chdir", "closerange", "setgroups", "setgid", "setuid",
                                                        "setuid", "umask", "execve"])
        self.assertEqual(self.m.calls[1:8], [("chdir", "/"), ("closerange", 3), ("setgroups", [SERVICE_GID]),
                                             ("setgid", SERVICE_GID), ("setuid", SERVICE_UID), ("setuid", 0),
                                             ("umask", 0o077)])
        _name, program, argv, env = self.m.calls[8]
        self.assertEqual(program, python)
        self.assertEqual(argv, [python, "-I", "-m", "lesto", *self.ARGV])
        # none of root's Lesto settings (LESTO_DB, BATON_PORT, a token), only the three packaged paths
        self.assertEqual(env, {"PATH": "/usr/bin", "LANG": "C", "LESTO_DATA_DIR": p.data_dir,
                               "LESTO_CONFIG_FILE": p.config, "LESTO_LOG_FILE": p.log_file, "HOME": p.data_dir,
                               "USER": "lesto", "LOGNAME": "lesto"})
        self.assertEqual(self.m.environ["LESTO_DATA_DIR"], "/somewhere/else", "this process's own is untouched")

    def test_every_data_command_switches_and_no_other(self):
        for argv in (["db", "current"], ["restore"], ["snapshot", "--reason", "x"], ["user", "list"],
                     ["token", "create", "a", "--local"], ["--as", "bot", "user", "list"], ["--as=bot", "user", "list"]):
            with self.subTest(argv=argv):
                del self.m.calls[:]
                self.assertTrue(layout.is_data_command(argv))
                self.m.dropped = False
                self.switch(argv)
                self.assertEqual(self.m.calls[-1][2][4:], argv)
        for argv in ([], ["ls"], ["token", "create", "a"], ["setup"], ["service", "install"], ["serve"], ["mcp"],
                     ["--as", "bot", "ls"], ["show", "user"]):
            with self.subTest(argv=argv):
                del self.m.calls[:]
                self.assertFalse(layout.is_data_command(argv))
                layout.reexec_as_service_account(argv, self.m.host(), self.m.paths)
                self.assertEqual(self.m.calls, [])

    def test_the_wrapper_switches_for_the_same_commands(self):
        sh = WRAPPER.read_text()
        self.assertIn("    " + "|".join(layout.DATA_COMMANDS) + ") data=1 ;;", sh)
        self.assertIn('token) for a in "$@"; do if [ "$a" = --local ]; then data=1; fi; done ;;', sh)
        for key, value in layout.service_paths_environment().items():
            self.assertIn(f"{key}=", sh)
            self.assertIn(value, sh)

    def test_nothing_happens_where_there_is_nothing_to_switch(self):
        cases = {"an ordinary user": dict(geteuid=lambda: USER_UID),
                 "the zip (its wrapper switched already)": dict(prefix="/opt/lesto/python"),
                 "a checkout": dict(checkout=True),
                 "the system Python": dict(prefix="/usr", base_prefix="/usr"),
                 "not Linux": dict(platform="darwin")}
        for name, over in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.switch(**over))
                self.assertEqual(self.m.calls, [])
        self.assertEqual(self.m.environ["LESTO_DATA_DIR"], "/somewhere/else")

    def test_a_root_owned_venv_that_is_no_server_is_left_alone(self):
        # a container that runs `lesto serve` as root from /venv: no service account, or no data directory
        os.rmdir(self.m.paths.data_dir)
        self.assertIsNone(self.switch())
        os.makedirs(self.m.paths.data_dir)
        del self.m.accounts["lesto"]
        self.assertIsNone(self.switch())
        self.assertEqual(self.m.calls, [])

    def test_the_service_account_gets_the_paths_it_has_not_set(self):
        self.m.euid = SERVICE_UID
        self.m.environ.update(LESTO_CONFIG_FILE="")
        self.assertIsNone(self.switch())
        p = self.m.paths
        self.assertEqual(self.m.calls, [("umask", 0o077)])
        self.assertEqual({k: v for k, v in self.m.environ.items() if k.startswith("LESTO_")},
                         {"LESTO_DATA_DIR": "/somewhere/else", "LESTO_CONFIG_FILE": p.config,
                          "LESTO_LOG_FILE": p.log_file, "LESTO_TOKEN": "t", "LESTO_DB": "/root/stray.db"})

    def test_root_does_not_switch_from_a_venv_it_may_not_run(self):
        self.m.own(self.m.prefix, recursive=True)
        self.refused(self.switch, "refusing: ", "is owned by uid", "Nothing was changed.")
        self.assertEqual(self.m.calls, [])

    def test_a_service_account_that_is_root_is_refused(self):
        self.m.add_account(uid=0, gid=0)
        self.refused(self.switch, "is root (uid 0)")
        self.assertEqual(self.m.calls, [])

    def test_a_switch_that_fails_never_goes_on_as_root(self):
        def no(*_args):
            raise PermissionError(1, "Operation not permitted")
        text = self.refused(lambda: self.switch(setuid=no), "lesto: cannot switch to the service account lesto",
                            "run this as that user")
        self.assertIn("Operation not permitted", text)
        self.assertNotIn("execve", [c[0] for c in self.m.calls])

    def test_a_drop_that_did_not_hold_runs_nothing(self):
        self.m.keeps_root = True        # setuid(0) works after the "drop"
        self.refused(self.switch, "did not give up root", "nothing was run")
        self.assertEqual([c[0] for c in self.m.calls][-2:], ["setuid", "setuid"])
        self.assertNotIn("execve", [c[0] for c in self.m.calls])

    def test_the_real_host_can_leave_and_close(self):
        host = layout.Host()
        self.assertIs(host.chdir, os.chdir)
        self.assertIs(host.closerange, os.closerange)
        self.assertGreaterEqual(layout._max_fd(), 256)


class ClientUrl(LayoutCase):
    def test_the_port_of_the_servers_config(self):
        config = self.m.tmp / "config.env"
        config.write_text("# written by lesto setup\nLESTO_PORT=7654\nLESTO_HOST=0.0.0.0\nLESTO_PORT=7700 \n")
        self.assertEqual(layout.service_url({}, config), "http://127.0.0.1:7700")
        self.assertEqual(layout.service_url({"LESTO_CONFIG_FILE": str(config)}), "http://127.0.0.1:7700")
        for name in ("LESTO_URL", "BATON_URL", "TICKETING_URL"):
            self.assertIsNone(layout.service_url({name: "http://example.test"}, config), name)

    def test_no_file_or_no_port_changes_nothing(self):
        self.assertIsNone(layout.service_url({}, self.m.tmp / "missing.env"))
        config = self.m.tmp / "config.env"
        for text in ("", "LESTO_PORT=abc\n", "#LESTO_PORT=7654\n", "LESTO_PORT=$(reboot)\n", "X_LESTO_PORT=1\n"):
            config.write_text(text)
            self.assertIsNone(layout.service_url({}, config), text)

    def test_the_wrapper_reads_the_same_line(self):
        self.assertIn(r"sed -n 's/^LESTO_PORT=\([0-9][0-9]*\)[[:space:]]*$/\1/p' \"$config\" | tail -n 1"
                      .replace('\\"', '"'), WRAPPER.read_text())


class CliWiring(LayoutCase):
    """lesto/cli.py calls the switch for the data commands and points the installed client at the service."""

    def setUp(self):
        super().setUp()
        from lesto import cli
        self.cli = cli

    def test_a_refusal_ends_the_command_with_exit_2(self):
        err = io.StringIO()
        with mock.patch.object(layout, "reexec_as_service_account",
                               side_effect=layout.Refused("refusing: not root's. Nothing was changed.")) as switch, \
                mock.patch.object(self.cli, "load", side_effect=AssertionError("the server was loaded")), \
                contextlib.redirect_stderr(err):
            self.assertEqual(self.cli.main(["user", "add", "ada", "--admin", "--local"]), 2)
        switch.assert_called_once_with(["user", "add", "ada", "--admin", "--local"])
        self.assertEqual(err.getvalue(), "refusing: not root's. Nothing was changed.\n")

    def test_only_data_commands_reach_the_switch(self):
        with mock.patch.object(layout, "reexec_as_service_account") as switch:
            self.assertIsNone(self.cli.as_service_account(["ls"]))
            self.assertIsNone(self.cli.as_service_account(["token", "create", "x"]))
            switch.assert_not_called()
            self.assertIsNone(self.cli.as_service_account(["db", "current"]))
            switch.assert_called_once_with(["db", "current"])

    def test_in_this_checkout_the_switch_is_a_no_op(self):
        self.assertIsNone(layout.reexec_as_service_account(["user", "list", "--local"]))

    def test_the_installed_client_finds_the_service_and_a_checkout_keeps_its_default(self):
        config = self.m.tmp / "config.env"
        config.write_text("LESTO_PORT=7654\n")
        installed = self.m.tmp / "pkg"
        installed.mkdir()
        (installed / "client.py").write_text("")
        with mock.patch.dict(os.environ, {"LESTO_CONFIG_FILE": str(config)}):
            for name in ("LESTO_URL", "BATON_URL", "TICKETING_URL"):
                os.environ.pop(name, None)
            self.cli.find_service(["ls"])
            self.assertNotIn("LESTO_URL", os.environ, "a checkout: bin/lesto's own default stays")
            with mock.patch.object(self.cli, "PKG", installed):
                self.cli.find_service(["ls"])
                self.assertEqual(os.environ["LESTO_URL"], "http://127.0.0.1:7654")
                os.environ["LESTO_URL"] = "http://example.test:1"
                self.cli.find_service(["ls"])
                self.assertEqual(os.environ["LESTO_URL"], "http://example.test:1", "the caller's choice wins")


class GuestScript(unittest.TestCase):
    """packaging/lima/guest-pip-smoke.sh is the Linux run of this ticket, for a throwaway VM (TKT-298). STATIC
    CHECKS ONLY: it has never been run, and this test does not run it either."""

    SCRIPT = ROOT / "packaging" / "lima" / "guest-pip-smoke.sh"

    def test_it_parses_and_refuses_a_machine_that_is_not_fresh(self):
        r = subprocess.run(["bash", "-n", str(self.SCRIPT)], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        text = self.SCRIPT.read_text()
        self.assertIn("WRITTEN, NEVER RUN", text)
        guard = text.index("this is not a fresh throwaway machine")
        for change in ("useradd ", "apt-get install", "python3 -m venv", "ln -s", "chmod g+w"):
            self.assertLess(guard, text.index("\n" + change) if "\n" + change in text else text.rindex(change),
                            f"{change!r} comes before the fresh-machine guard")
        for path in ("/opt/lesto-venv", "/etc/lesto", "/var/lib/lesto", "/etc/systemd/system/lesto.service"):
            self.assertIn(path, text[:guard])

    def test_it_types_the_documented_commands(self):
        text = self.SCRIPT.read_text()
        for line in ('python3 -m venv "$VENV"', '"$VENV/bin/pip" install -q "$FIRST"', 'ln -s "$VENV/bin/lesto" "$LINK"',
                     "lesto setup --unattended", "lesto service install", "lesto setup --first-admin --admin",
                     '"$VENV/bin/pip" install -q -U "$WHEEL"', "lesto service restart", "lesto service uninstall"):
            self.assertIn(line, text)


class NoOverride(unittest.TestCase):
    def test_the_module_reads_no_path_from_the_environment(self):
        """ADR-0013 §6: no test root in an operator's shell. The environment is used for two things only: it is
        handed on to the command that runs as the service account, and the client's own LESTO_URL and
        LESTO_CONFIG_FILE (a user's choice of server, never a path root acts on)."""
        text = (ROOT / "lesto" / "layout.py").read_text()
        self.assertNotIn("getenv", text)
        self.assertEqual(text.count("os.environ"), 1, "only Host's default, which the switch passes on")
        check = text[text.index("# ---- the check") if "# ---- the check" in text else 0:text.index("def service_url")]
        self.assertNotIn("LESTO_CONFIG_FILE\")", check)
        self.assertEqual(re.findall(r"environ\.get\(([^)]*)\)", check), ["key"])


if __name__ == "__main__":
    unittest.main()
