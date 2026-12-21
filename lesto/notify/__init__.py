"""Notifications to real people (TKT-231): the rules (rules.py), the Telegram sender (telegram.py) and the
delivery worker (worker.py) that reads the change feed after a per-person cursor.

The `events` table is the only source (the transactional outbox, ADR-0009 §7); nothing here adds a second event
store or touches the write path of a ticket. Generic signed webhooks (TKT-92) will plug a second sender into the
same worker.
"""
