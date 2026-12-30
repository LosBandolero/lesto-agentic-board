"""`lesto setup --first-admin`: the first administrator of a new install (TKT-257; ADR-0017 §7). Stdlib only.

  sudo lesto setup --first-admin                                   asks: the name (blank to skip), the password twice
  sudo lesto setup --first-admin --admin NAME --password-stdin     no prompts; the password is the first line of stdin
  sudo lesto setup --first-admin --unattended                      no prompts, creates nothing: says what is missing

It is its own step, not a question of the configuration run, because the wizard writes the settings before the
database exists (the first start creates and migrates it) and stops for a running server, while an account can only
be written into a migrated database. So it runs once Lesto is up; install.sh runs it right after the health wait.

The rules are those of `lesto user add NAME --admin --local`, because that command does the work: this module only
asks, then runs it. Nothing is asked and nothing is written when a user already exists.

Who writes: the account that owns the data directory, never root. Run as root on a packaged install, the command is
started as the service account (Layout.service_user) with the packaged paths in its environment, so no database
file, -wal or -shm ever belongs to root (TKT-214's failure). Run as anyone else it refuses and shows the command.

The password: read without echo (getpass on a terminal) or from standard input; handed to the command on ITS standard
input and nowhere else. It is never an argument, never in the environment, never written to a file, and never
printed or logged: the command's own messages are shown, and they never quote it.

Exit codes (lesto/setup.py's): 0 created, or nothing to do (a user exists, the name was left blank, or --unattended
without --admin); 1 the command failed; 2 refused (not root, the database is not ready, a name or password the rules
refuse, flags that do not fit); 3 no more input.
"""
import os
import pwd
import subprocess
import sys
from pathlib import Path

from lesto import configfile, publicurl

OK, WRITE_ERROR, REFUSED, FAILED = 0, 1, 2, 3
PKG = Path(__file__).resolve().parent
ENV_PREFIXES = ("LESTO_", "BATON_", "TICKETING_")   # none of the caller's settings reaches the command
TIMEOUT = 180                                        # seconds; one hash and one short transaction
HAND_COMMAND = "sudo lesto user add NAME --admin --local"
STEP_COMMAND = "sudo lesto setup --first-admin"
PROMPT = "First administrator (blank to skip)"
INTRO = ("The first administrator: a user name and a password for the board. Once a user exists the board asks for "
         "a login, and the API for a login or a token.")
TOKEN_COMMAND = "sudo lesto token create admin --scope admin --local"
NO_USER = ("No user exists yet, so nobody can sign in. To create the first administrator: "
           f"{STEP_COMMAND}   (or: {HAND_COMMAND}).")
# What is open meanwhile is what config.env says (TKT-296, TKT-335): a service install requires accounts unless
# the operator chose "local only", so the usual answer is: nothing, and agents need a token.
CLOSED_NOTE = (" Until then the board answers nothing but its login page, and the lesto command and agents on this "
               f"machine need a token: {TOKEN_COMMAND}")
OPEN_NOTE = (" Until then this board works on this machine without a login: {config} does not set "
             "LESTO_AUTH=accounts. If a proxy or a tunnel forwards to its port, close it first: sudo lesto setup")
UNKNOWN_NOTE = (" Until then a server whose settings require accounts (LESTO_AUTH=accounts, a public web address) "
                "answers nothing but its login page; one without works on this machine without a login.")


def no_user_note(layout):
    """NO_USER and what holds until the first user exists, read from the install's config.env exactly as the server
    reads it (lesto/configfile.py: the first line of a key, the newest prefix). A file that cannot be read gets the
    neutral sentence."""
    try:
        values = configfile.values(Path(layout.config).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return NO_USER + UNKNOWN_NOTE
    closed = (configfile.auth_closed(values)
              or configfile.setting(values, "HOST", "127.0.0.1") not in configfile.LOOPBACK_HOSTS
              or publicurl.kind(configfile.setting(values, "PUBLIC_URL", "")) in publicurl.FAIL_CLOSED)
    return NO_USER + (CLOSED_NOTE if closed else OPEN_NOTE.format(config=layout.config))


class Refused(Exception):
    """End the step with `code` after printing `message`."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def user_command(args):
    """The argv of `lesto user <args> --local` on this install's own interpreter: the module of an installed
    package (-I, as the packaged wrapper), or server.py of a checkout (only the tests get here that way)."""
    server = PKG.parent / "server.py"
    if (PKG / "server.py").is_file() or not server.is_file():
        return [sys.executable, "-I", "-m", "lesto", "user", *args, "--local"]
    return [sys.executable, "-I", str(server), "user", *args, "--local"]


def owner_environment(layout, environ):
    """The command's environment: the caller's without any Lesto setting, plus the install's three paths."""
    env = {k: v for k, v in environ.items() if not k.startswith(ENV_PREFIXES)}
    env["LESTO_DATA_DIR"] = str(layout.data_dir)
    env["LESTO_CONFIG_FILE"] = str(layout.config)
    if layout.log_file:
        env["LESTO_LOG_FILE"] = str(layout.log_file)
    return env


def switch_to(layout, euid, lookup=None):
    """The subprocess arguments that make the command run as the owner of the data directory: empty when the layout
    names no account (the tests) or we already are that account. Refuses when the account is unknown, and when we
    are neither root nor that account (the command to run is in the message)."""
    name = layout.service_user
    if not name:
        return {}
    try:
        account = (lookup or pwd.getpwnam)(name)
    except KeyError:
        raise Refused(REFUSED, f"refusing: the service account '{name}' does not exist; run the installer first (a pip "
                               "install: sudo lesto setup)") from None
    if euid == account.pw_uid:
        return {}
    if euid != 0:
        raise Refused(REFUSED, f"refusing: the first administrator is written as '{name}', the owner of "
                               f"{layout.data_dir}; run: {STEP_COMMAND}")
    return {"user": account.pw_uid, "group": account.pw_gid,
            "extra_groups": os.getgrouplist(name, account.pw_gid),
            "env_update": {"HOME": account.pw_dir, "USER": name, "LOGNAME": name}}


def run_user(layout, args, environ, password=None, euid=None, runner=subprocess.run):
    """Run `lesto user <args> --local` as the data owner. The password, when there is one, is the first line of the
    command's standard input. Returns (exit code, stdout, stderr)."""
    switch = switch_to(layout, os.geteuid() if euid is None else euid)
    env = owner_environment(layout, environ)
    env.update(switch.pop("env_update", {}))
    try:
        done = runner(user_command(args), input="" if password is None else password + "\n", env=env, cwd="/",
                      capture_output=True, text=True, timeout=TIMEOUT, umask=0o077, **switch)
    except subprocess.TimeoutExpired:
        raise Refused(WRITE_ERROR, f"error: `lesto user {args[0]}` did not finish within {TIMEOUT}s") from None
    except OSError as e:
        raise Refused(WRITE_ERROR, f"error: cannot run `lesto user {args[0]}`: {e}") from None
    return done.returncode, done.stdout, done.stderr


def clean(text, password=None):
    """The command's message for the person: its last non-empty line, with the password (which the command never
    prints) cut out all the same."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    line = lines[-1] if lines else ""
    return line.replace(password, "[password]") if password else line


def count_users(layout, environ, euid=None, runner=subprocess.run):
    """How many users the database has. Refuses (exit 2) when the database can't be asked yet: it does not exist
    or is not migrated (the first start does that), or its settings are refused."""
    code, out, err = run_user(layout, ["list"], environ, euid=euid, runner=runner)
    if code == OK:
        return sum(1 for ln in out.splitlines() if ln.strip())
    why = clean(err) or f"lesto user list ended with exit {code}"
    if code == REFUSED:
        raise Refused(REFUSED, f"{why}\nThe first administrator can be created once Lesto has started: {STEP_COMMAND}")
    raise Refused(WRITE_ERROR, why)


def create(layout, environ, name, password, euid=None, runner=subprocess.run):
    """(exit code, message) of `lesto user add NAME --admin --local --password-stdin`."""
    code, _out, err = run_user(layout, ["add", name, "--admin", "--password-stdin"], environ, password=password,
                               euid=euid, runner=runner)
    return code, clean(err, password)


def ask_and_create(layout, environ, console, euid=None, runner=subprocess.run):
    """The interactive question. A refused name or password (the command's own rules and words) and two passwords
    that differ go back to the name, where a blank answer skips."""
    console.say(INTRO)
    while True:
        name = console.ask(PROMPT).strip()
        if not name:
            console.say("No administrator was created. " + no_user_note(layout))
            return OK
        if name.startswith("-"):
            console.say("  a user name starts with a letter or a digit")
            continue
        first = console.ask_secret(f"Password for {name} (at least 12 characters; not shown)")
        if console.ask_secret("Again") != first:
            console.say("  the two passwords differ")
            continue
        code, message = create(layout, environ, name, first, euid=euid, runner=runner)
        if code == OK:
            console.say(message or f"created user '{name}' (admin)")
            console.say(f"Log in to the board as {name}. More users: the board's Users screen, or `lesto user add`.")
            return OK
        if code != REFUSED:
            raise Refused(WRITE_ERROR, message or f"error: lesto user add ended with exit {code}")
        console.say("  " + message.removeprefix("refusing: "))


def run(args, layout, root, console, environ, euid=None, runner=subprocess.run):
    """The step. `args` has .admin (a name or None), .password_stdin and .unattended."""
    if not root:
        raise Refused(REFUSED, f"refusing: this must run as root ({STEP_COMMAND}); nothing was changed")
    if args.admin is not None and not args.password_stdin:
        raise Refused(REFUSED, "refusing: --admin NAME needs --password-stdin (the password is the first line of "
                               "standard input; it is never an argument)")
    if args.password_stdin and args.admin is None:
        raise Refused(REFUSED, "refusing: --password-stdin needs --admin NAME")
    name = (args.admin or "").strip()
    if args.admin is not None and (not name or name.startswith("-")):
        raise Refused(REFUSED, "refusing: --admin needs a user name")
    # read before anything else, so a refusal below never leaves the secret waiting on the pipe for another reader
    password = console.read_line() if args.password_stdin else None
    if count_users(layout, environ, euid=euid, runner=runner):
        console.say("A user already exists: no first administrator is needed (lesto user list --local shows them).")
        return OK
    if args.admin is not None:
        code, message = create(layout, environ, name, password, euid=euid, runner=runner)
        if code != OK:
            raise Refused(REFUSED if code == REFUSED else WRITE_ERROR,
                          message or f"error: lesto user add ended with exit {code}")
        console.say(message or f"created user '{name}' (admin)")
        return OK
    if args.unattended:
        console.say(no_user_note(layout))
        return OK
    return ask_and_create(layout, environ, console, euid=euid, runner=runner)
