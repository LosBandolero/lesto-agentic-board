"""The `lesto` command of the installed package (TKT-62).

  lesto serve [--host H] [--port P] [--data-dir D]   run the server in the foreground
  lesto mcp                                          the stdio MCP server (claude mcp add lesto -- lesto mcp)
  lesto db current|history|upgrade [--sql]|stamp     schema migrations of the database `serve` uses (TKT-68)
  lesto db copy --from URL|PATH --to URL|PATH        copy a stopped instance into a new database, verified (TKT-124)
  lesto restore [SNAPSHOT]                           list the snapshots, or restore one into the stopped instance's
                                                     SQLite database (TKT-174)
  lesto snapshot [--reason NAME]                     an offline snapshot of the stopped instance's SQLite database
                                                     (install.sh: --reason preupgrade-<old>, capped at 3; TKT-210)
  lesto token create|list|revoke ... --local         API tokens written straight into the database `serve` uses
                                                     (the first admin token when tokens are required; TKT-84)
  lesto user add|passwd|disable|enable|list --local  user accounts written straight into that database: the
                                                     first admin, a locked-out admin's password (TKT-243)
  lesto service print|install|uninstall|start|stop|restart|status
                                                     the system service of a packaged install: systemd or
                                                     launchd (lesto/service.py, ADR-0013 §4; TKT-209). install,
                                                     start and restart refuse on any other install (pipx, uvx,
                                                     pip, a checkout): bin/setup, then bin/install-service
                                                     in a clone (TKT-271)
  lesto setup [--unattended [--answers-file FILE]]   the configuration wizard of every installer: database, port,
                                                     network; writes /etc/lesto/config.env (root; lesto/setup.py,
                                                     ADR-0013 §5; TKT-196). Exit 0 written, 1 write error, 2 refused, 3 failed
  lesto <anything else>                              the CLI client, as bin/lesto in a checkout (lesto --help)

Stdlib only, and it imports the server only for `serve`, `db`, `restore`, `snapshot`, `token --local` and `user`, so the CLI,
`lesto mcp`, `lesto service` and `lesto setup` never load a third-party module (ADR-0010 §7).
"""
import argparse
import importlib
import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path

PKG = Path(__file__).resolve().parent
# Where each module lives in a git checkout (python3 -m lesto from the checkout). The wheel puts them in
# this package as lesto/<name>.py instead (pyproject.toml, force-include).
CHECKOUT_SOURCES = {"server": "server.py", "mcp_server": "mcp_server.py", "client": "bin/lesto"}


def load(name):
    """lesto.<name> from the installed package, else the checkout's file of the same module."""
    if (PKG / f"{name}.py").is_file():
        return importlib.import_module(f"lesto.{name}")
    path = PKG.parent / CHECKOUT_SOURCES[name]
    loader = importlib.machinery.SourceFileLoader(f"lesto_checkout_{name}", str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def serve(argv):
    p = argparse.ArgumentParser(prog="lesto serve", description=(
        "Run the Lesto server in the foreground. Options override LESTO_HOST, LESTO_PORT and LESTO_DATA_DIR. "
        "The data dir (DB, config.env, snapshots) defaults to the platform data dir, e.g. "
        "~/Library/Application Support/lesto or ~/.local/share/lesto; LESTO_DB names a DB file instead."))
    p.add_argument("--host", help="address to listen on (default 127.0.0.1)")
    p.add_argument("--port", type=int, help="port (default 7777)")
    p.add_argument("--data-dir", help="folder for the database, config.env and snapshots")
    a = p.parse_args(argv)
    # The server reads its settings when it is imported, so set them first.
    if a.host:
        os.environ["LESTO_HOST"] = a.host
    if a.port is not None:
        os.environ["LESTO_PORT"] = str(a.port)
    if a.data_dir:
        os.environ["LESTO_DATA_DIR"] = str(Path(a.data_dir).expanduser().resolve())
    return load("server").main()


def mcp(argv):
    if argv:
        sys.exit("usage: lesto mcp   (settings: LESTO_URL, LESTO_ACTOR, LESTO_TOKEN or LESTO_TOKEN_FILE; "
                 "LESTO_TOKEN wins when both are set)")
    return load("mcp_server").main()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "serve":
        return serve(argv[1:])
    if argv and argv[0] == "mcp":
        return mcp(argv[1:])
    if argv and argv[0] == "db":
        return load("server").db_main(argv[1:])
    if argv and argv[0] == "restore":
        return load("server").restore_main(argv[1:])
    if argv and argv[0] == "snapshot":
        return load("server").snapshot_main(argv[1:])
    if argv and argv[0] == "token" and "--local" in argv[1:]:  # the bootstrap: the server's code, its database
        return load("server").token_main(argv[1:])
    # `lesto user ...` is only ever --local: accounts over the API belong to the board (TKT-243). The global
    # `--as NAME` before it is accepted and ignored: a user command records no agent.
    rest = argv[2:] if argv[:1] == ["--as"] else argv[1:] if argv[:1] and argv[0].startswith("--as=") else argv
    if rest[:1] == ["user"]:
        return load("server").user_main(rest[1:])
    if argv and argv[0] == "setup":
        from lesto import setup as wizard   # stdlib at import; the database rules load their drivers lazily
        return wizard.main(argv[1:])
    if argv and argv[0] == "service":
        from lesto import service   # stdlib only; part of the package in checkouts and wheels alike
        return service.main(argv[1:])
    sys.argv = ["lesto", *argv]  # the client parses sys.argv and names itself after argv[0]
    return load("client").main()


if __name__ == "__main__":
    sys.exit(main())
