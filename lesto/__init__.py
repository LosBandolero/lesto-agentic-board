"""Lesto, the installable package (TKT-62).

In a git checkout this folder holds the `lesto` command (cli.py) and `lesto service` (service.py, TKT-209);
server.py, mcp_server.py, bin/lesto and static/ stay at the top of the checkout, where bin/start, launchd and
every existing MCP registration expect them.
The wheel maps them into this package (pyproject.toml, [tool.hatch.build.targets.wheel.force-include]):

    server.py      -> lesto/server.py        bin/lesto  -> lesto/client.py
    mcp_server.py  -> lesto/mcp_server.py    static/    -> lesto/static/
    VERSION        -> lesto/VERSION

New subpackages (lesto/storage/, ADR-0010) live here in the checkout too and ship as they are.
Stdlib only: importing lesto must never pull in a third-party module (the CLI and `lesto mcp` use it).
"""
