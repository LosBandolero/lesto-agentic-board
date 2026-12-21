"""User accounts (TKT-242; revision 0006; ADR-0017). Storage only: no hashing, no policy, no routes (TKT-243).

- username keeps the spelling given; username_key = schema.name_key(username), computed here, never SQL lower().
  create() refuses a taken key (UsernameTaken) before inserting; callers run it inside Store.write, whose
  write lock serialises it with any other creation.
- password_hash is the self-describing string the auth layer produces; it is returned only by by_username_key()
  (the login probe) and by_id(with_hash=True), and never by list().
- users are disabled (disabled_at), never deleted. admin_count_active() must be read in the same write transaction as
  the change it guards (disabling or demoting the last active admin).
Every user dict is {id, username, display_name, role, must_change_password, disabled_at, created_at,
password_changed_at}, timestamps as stored text.
"""
from sqlalchemy import func, insert, select, update

from ..schema import name_key, users
from ._base import Repo, utc_text

ROLES = ("viewer", "member", "admin")

_PUBLIC = (users.c.id, users.c.username, users.c.display_name, users.c.role, users.c.must_change_password,
           utc_text(users.c.disabled_at).label("disabled_at"), utc_text(users.c.created_at).label("created_at"),
           utc_text(users.c.password_changed_at).label("password_changed_at"))


class UsernameTaken(ValueError):
    """A user with this username (ignoring case) exists."""


class UnknownUser(LookupError):
    def __init__(self, ref):
        super().__init__(f"no user {ref}")
        self.ref = ref


class UsersRepo(Repo):
    def by_username_key(self, key):
        """The login probe: the user whose username_key is `key` (the caller passes name_key(username)), with
        password_hash, or None. One probe of the unique index."""
        return self.row(select(*_PUBLIC, users.c.password_hash).where(users.c.username_key == key))

    def by_id(self, user_id, with_hash=False):
        cols = (*_PUBLIC, users.c.password_hash) if with_hash else _PUBLIC
        return self.row(select(*cols).where(users.c.id == user_id))

    def list(self):
        return self.rows(select(*_PUBLIC).order_by(users.c.id))

    def count(self):
        return self.scalar(select(func.count()).select_from(users))

    def admin_count_active(self):
        return self.scalar(select(func.count()).select_from(users)
                           .where(users.c.role == "admin", users.c.disabled_at.is_(None)))

    def create(self, username, password_hash, role, created_at, display_name="", must_change_password=False):
        """The new user's id. UsernameTaken if the key exists; ValueError for an unknown role."""
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        key = name_key(username)
        if self.scalar(select(users.c.id).where(users.c.username_key == key)) is not None:
            raise UsernameTaken(username)
        return self.scalar(insert(users).values(
            username=username, username_key=key, display_name=display_name, password_hash=password_hash, role=role,
            must_change_password=must_change_password, created_at=created_at, password_changed_at=created_at)
            .returning(users.c.id))

    def _update(self, user_id, **values):
        if self.conn.execute(update(users).where(users.c.id == user_id).values(**values)).rowcount != 1:
            raise UnknownUser(user_id)

    def set_password(self, user_id, password_hash, at, must_change=False):
        self._update(user_id, password_hash=password_hash, password_changed_at=at, must_change_password=must_change)

    def upgrade_hash(self, user_id, password_hash):
        """Replace the hash with a stronger one of the same password (at login); the password did not change."""
        self._update(user_id, password_hash=password_hash)

    def set_role(self, user_id, role):
        if role not in ROLES:
            raise ValueError(f"unknown role {role!r}")
        self._update(user_id, role=role)

    def set_disabled(self, user_id, at):
        """at: the time to disable the user, or None to enable them again."""
        self._update(user_id, disabled_at=at)

    def set_display_name(self, user_id, display_name):
        self._update(user_id, display_name=display_name)
