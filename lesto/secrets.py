"""Secret files on disk (TKT-194, ADR-0013 §3 and §5): the database password file, and the permission-safe
writer that `lesto setup` (TKT-196) also uses for config.env. Stdlib only, POSIX modes and owners; Windows ACLs
are v1.1.0.

- write_file(path, content, mode, owner, group): a temp file in the same directory, created 0600 and chmod'd to
  `mode` (and chown'd) **before** any content is written, fsync'd, renamed over `path` with os.replace, then the
  directory fsync'd. A reader sees the old file or the new one, never a half-written or a world-readable one; on
  any error the temp file is removed and the old file is intact (the wizard's exit 1 contract).
- write_secret(path, secret, owner, group): write_file with mode 0600 and exactly one trailing newline, the form
  dbconfig's reader expects (it drops one).
- private_file_problem(path): why `path` is not a private file of the running user (group/world bits set, another
  owner, not a regular file), as one line that quotes the path and never its content; None when it is fine. The
  server, `lesto db`, `lesto restore`, `lesto token --local` and `db copy` refuse a password file that fails it.

Nothing here logs or prints: a message is returned to the caller, who decides. No message ever holds the secret.
"""
import os
import stat
from pathlib import Path

PRIVATE = 0o600      # the mode of a secret file
EXPOSED_BITS = 0o077  # any of these on a secret file: readable or writable by group or others


def resolve_owner(owner=None, group=None):
    """(uid, gid) for os.chown: -1 leaves one unchanged. Names are looked up (pwd/grp); an unknown name raises
    LookupError before anything is written. Numbers (int or digit strings) are taken as they are."""
    return _lookup_id(owner, "user"), _lookup_id(group, "group")


def _lookup_id(value, kind):
    if value is None or value == "":
        return -1
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    if kind == "user":
        import pwd
        try:
            return pwd.getpwnam(text).pw_uid
        except KeyError:
            raise LookupError(f"unknown user {text!r}") from None
    import grp
    try:
        return grp.getgrnam(text).gr_gid
    except KeyError:
        raise LookupError(f"unknown group {text!r}") from None


def account_name(uid):
    """The account's name, or the number as text when no account has that uid."""
    try:
        import pwd
        return pwd.getpwuid(uid).pw_name
    except (ImportError, KeyError):
        return str(uid)


def describe_uid(uid):
    """`lesto (uid 302)` when the account exists, else `uid 302`; for messages."""
    name = account_name(uid)
    return f"uid {uid}" if name == str(uid) else f"{name} (uid {uid})"


def write_file(path, content, mode=PRIVATE, owner=None, group=None):
    """Write `content` (str, UTF-8, or bytes) to `path` atomically, durably and with `mode` (and the owner and
    group, when given) in place before the first byte lands. Returns the Path. Raises LookupError for an unknown
    owner or group (nothing touched) and OSError for anything else (the temp file is removed; `path`, if it
    existed, is as it was)."""
    path = Path(path)
    data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    uid, gid = resolve_owner(owner, group)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(tmp, flags, PRIVATE)  # the umask may widen this; fchmod below is what counts
    try:
        try:
            os.fchmod(fd, mode)
            if uid != -1 or gid != -1:
                os.fchown(fd, uid, gid)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)
    return path


def write_secret(path, secret, owner=None, group=None):
    """`secret` as the one line of a 0600 file (one trailing newline, which the reader drops)."""
    text = secret if secret.endswith("\n") else secret + "\n"
    return write_file(path, text, PRIVATE, owner, group)


def _fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private_file_problem(path, uid=None):
    """One line saying why `path` is not a private file of `uid` (default: the running user), or None. A file
    that can't be stat'ed is None too: the reader reports that with its own message. Quotes the path, never the
    content."""
    path = Path(path)
    try:
        st = os.stat(path)
    except OSError:
        return None
    me = os.geteuid() if uid is None else uid
    if not stat.S_ISREG(st.st_mode):
        return f"{path} is not a regular file"
    if st.st_uid != me:
        return (f"{path} is owned by {describe_uid(st.st_uid)}, not by the user running Lesto "
                f"({describe_uid(me)}); run: chown {account_name(me)} {path}")
    mode = stat.S_IMODE(st.st_mode)
    if mode & EXPOSED_BITS:
        return f"{path} is readable by group or others (mode {mode:03o}); run: chmod 600 {path}"
    return None
