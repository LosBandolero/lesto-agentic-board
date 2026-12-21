"""The HTTP API's building blocks that don't need the server (ADR-0009): errors and their envelope, the route table's
machinery and strict request parsing, the v1 request-body validator. Standard library only.

The v1 handlers live in lesto/api/v1.py; they reach the domain logic through the server module they are installed
into (v1.install), so a running server.py is never imported twice.
"""
