"""Does this settings file make the server require accounts? The one question install.sh asks (TKT-336). Stdlib only.

install.sh decides nothing about access itself and names no key or value of config.env (TKT-335): it runs
`main(["access", FILE])` through the bundled `python3 -I -c` and gets one word back. The reading is
lesto/configfile.py's, the reader that matches server.py (the first line of a key wins, the older prefixes), plus
lesto/publicurl.py for the address: a public or unreadable LESTO_PUBLIC_URL requires accounts too, as in the server.

Not read here: the bind (install.sh has its own question for network `all`) and the server process's environment.
"""
import sys
from pathlib import Path

from lesto import configfile, publicurl


def requires_accounts(path):
    """True when the server, started on the settings file at `path`, requires accounts whatever its bind. A file
    that is not there is an empty one, as for the server. An unreadable file raises (OSError, UnicodeError): the
    server would not start on it either."""
    path = Path(path)
    found = configfile.values(path.read_text()) if path.is_file() else {}
    address = (configfile.setting(found, "PUBLIC_URL") or "").strip()
    return configfile.auth_closed(found) or publicurl.kind(address) in publicurl.FAIL_CLOSED


def main(argv):
    """`access FILE`: prints `accounts` or `open`. Exit 0 with one of the two words; 1 when the file cannot be
    read; 2 for a wrong call."""
    if len(argv) != 2 or argv[0] != "access":
        return 2
    try:
        print("accounts" if requires_accounts(argv[1]) else "open")
    except (OSError, UnicodeError):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
