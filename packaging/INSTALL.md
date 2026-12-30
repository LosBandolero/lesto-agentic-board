<!-- LESTO-PLACEHOLDER: the installer guide is TKT-206 (docs/install-guide.md). When that file exists,
the release build puts it into the zips as INSTALL.md instead of this one. -->
# Installing Lesto

This guide is a placeholder in this build. The installer guide (TKT-206) is not written yet, and `install.sh` is
a placeholder too (TKT-198, TKT-199).

Without a zip, on Linux: Lesto from PyPI in a virtual environment that root owns can be the same system service
(`sudo lesto setup`, `sudo lesto service install`, `sudo lesto setup --first-admin`). The commands are in
docs/operating.md, "Server from pip" (TKT-310). Two rules for that route: make the venv and run pip with
`umask 022` (a root shell with `umask 077` makes the packages unreadable by the service account; the fix is
`sudo chmod -R go+rX /opt/lesto-venv`), and never run `sudo python3 -m lesto` (or any `sudo python`) from a
directory others can write: Python imports a `lesto/` folder found there, as root, before any check. Use
`sudo lesto`.

The pip route and the zip route: pick one per machine. `install.sh` and `uninstall.sh` refuse (exit 2, nothing
changed) on a machine whose service was installed from a pip virtual environment, as `lesto service install` from
a venv refuses over a zip install. To switch, run `sudo lesto service uninstall` from the install you leave first;
the data in `/var/lib/lesto` and `/etc/lesto` stays and the other route reuses it (moving to the zip, also remove
the venv's `/usr/local/bin/lesto` link). When `install.sh` or `uninstall.sh` refuses for this reason it prints
the steps one command per line, each with a `#` line above it that says what it is for: every line can be pasted
into a shell as it is.

Both routes are closed by default (TKT-335): `lesto setup` writes `LESTO_AUTH=accounts`, so from its first start
the board shows only its login page. Nobody can sign in until `sudo lesto setup --first-admin` has made the first
administrator, and the `lesto` command and agents on the same machine need a token
(`sudo lesto token create admin --scope admin --local`). To use the board without a login on this machine only,
answer `yes` to the wizard's last question, or set `LESTO_SETUP_ACCESS=local-only` for an unattended install; do
that only when nothing, no proxy or tunnel, forwards to Lesto's port. Unattended, `LESTO_SETUP_ACCESS` takes
`accounts` (the default) or `local-only`; any other value is exit 2 and nothing is written. An upgrade does not
change the access of an existing install: see "Upgrading" in CHANGELOG.md.

The first admin token. When the settings the wizard wrote require accounts (`LESTO_AUTH=accounts` in
`/etc/lesto/config.env`) or the network is `all`, the `lesto` command and the agents on the machine need a token.
`install.sh` makes the first one once the service answers: it prints it once on the terminal, or with
`--unattended` writes it to `/etc/lesto/admin-token` (mode 0600, root's; `LESTO_SETUP_TOKEN_FILE` names another
file) and prints only the path. Use it as `LESTO_TOKEN`, for example
`export LESTO_TOKEN="$(sudo cat /etc/lesto/admin-token)"`. It makes none when the board is open on this machine
only, none on a later upgrade or repair, and never a second one while an admin token exists.
`uninstall.sh --purge` deletes `/etc/lesto` and the token file with it. By hand:
`sudo lesto token create admin --scope admin --local`. If the service did not come up on the first install, fix
the cause and start it (`sudo lesto service restart`), then create the token and the first administrator by hand
with that command and `sudo lesto setup --first-admin`: a second run of `install.sh` is a repair, which makes
neither.
