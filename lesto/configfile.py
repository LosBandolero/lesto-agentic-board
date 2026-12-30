"""config.env as the server reads it, for the programs that must not read it differently (TKT-335). Stdlib only.

server.py loads the file with `os.environ.setdefault` per line, so **the first line of a key wins**, and a setting is
then looked up under its prefixes, newest first (LESTO_, BATON_, TICKETING_): `LESTO_AUTH=accounts` followed by
`LESTO_AUTH=none` is a closed board, and `BATON_AUTH=none` beside `LESTO_AUTH=accounts` is one too. The setup
wizard (lesto/setup.py) and the first-admin step (lesto/first_admin.py) decide and say things about access from
this file; a reader of their own that took the last line would tell an operator a board is closed while the server
runs it open, or write a file that opens it. tests/test_setup_wizard.py runs server.py's own loader beside this one.

Not read here: the server process's environment, which wins over the file (the service unit sets only
LESTO_CONFIG_FILE and the paths).
"""
PREFIXES = ("LESTO_", "BATON_", "TICKETING_")       # server.py's ENV_PREFIXES, in its order
ON = ("1", "true", "yes", "on")                     # what the server takes as a switch that is on
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def split(line):
    """(KEY, value) of a settings line as the server takes it, or None for a blank line, a comment or a line
    without `=`. The value loses its surrounding white space and quotes."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#") or "=" not in stripped:
        return None
    key, value = stripped.split("=", 1)
    return key.strip(), value.strip().strip('"').strip("'")


def values(text):
    """{KEY: value} of a config.env text: the first line of each key."""
    found = {}
    for line in text.splitlines():
        pair = split(line)
        if pair is not None:
            found.setdefault(*pair)
    return found


def names(name):
    """The keys a setting may be written under: LESTO_<name> and the two older prefixes."""
    return tuple(prefix + name for prefix in PREFIXES)


def setting(found, name, default=None):
    """The value the server uses for LESTO_<name>: the newest prefix that is in the file, even when it is empty."""
    for key in names(name):
        if key in found:
            return found[key]
    return default


def is_on(found, name):
    return (setting(found, name, "") or "").strip().lower() in ON


def auth_closed(found):
    """True when LESTO_AUTH or LESTO_REQUIRE_TOKEN in the file require accounts by themselves: any LESTO_AUTH value
    but empty and `none` (one the server does not know fails closed there too), or the switch."""
    return (setting(found, "AUTH", "") or "").strip().lower() not in ("", "none") or is_on(found, "REQUIRE_TOKEN")
