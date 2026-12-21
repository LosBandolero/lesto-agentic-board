"""Case-insensitive matching of keys and names: the one place for it (ADR-0010 §3, "case-insensitive matching").

Since revision 0002 (TKT-119):
- project keys are stored upper case (CHECK ck_projects_key_upper; create_project upper-cases and allows only
  A-Z0-9), so a lookup upper-cases the given key in Python, ASCII only
- workflow names match through workflows.name_key and labels through ticket_labels.label_key; both keys are
  str.lower() computed in Python (name_key/label_key below), in the write path and in 0002's backfill, never SQL
  lower(), whose folding differs by dialect
- workflow names are listed in the legacy NOCASE order (ASCII folding, then code point), sorted in Python
"""

_UPPER = str.maketrans("abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_upper(value):
    return str(value).translate(_UPPER)


def ascii_fold(value):
    """SQLite NOCASE's folding: ASCII letters only."""
    return str(value).translate(_LOWER)


def name_key(value):
    """workflows.name_key for a workflow name."""
    return str(value).lower()


def label_key(value):
    """ticket_labels.label_key for a label."""
    return str(value).lower()


def project_key_matches(column, key):
    """projects.key = key, ignoring case."""
    return column == ascii_upper(key)


def workflow_name_matches(workflows, name):
    """The workflow called `name`, ignoring case: workflows.name_key = name_key(name)."""
    return workflows.c.name_key == name_key(name)


def workflow_name_sort_key(name):
    """The legacy ORDER BY name COLLATE NOCASE: ASCII folding, then the exact name (code point order)."""
    return (ascii_fold(name), str(name))
