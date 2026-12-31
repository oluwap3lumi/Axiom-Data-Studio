"""Key and token files Axiom creates or reads itself (ADR-025).

Used for the files under ``<AXIOM_HOME>/secrets/`` (local mode and development) and for
key files an operator names explicitly. A key file must be a regular file, not a symbolic
link, and on POSIX systems it must not be readable or writable by anyone but its owner (mode
0600 or stricter). Files are created with ``O_EXCL`` and mode 0600, so an existing key is
never overwritten and no other user ever sees it. Windows has no POSIX modes: there the
file inherits the directory's access control list, which the operator must restrict.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from axiom_engine.errors import EngineError

MAX_KEY_FILE_BYTES = 64 * 1024


def check_private(path: Path, what: str) -> None:
    """Refuse a symbolic link, a non-file, or (POSIX) a file others may read or write."""
    if path.is_symlink():
        raise EngineError("unsafe_path", f"The {what} is a symbolic link.")
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise EngineError("unsafe_path", f"The {what} is not a regular file.")
    if sys.platform != "win32" and st.st_mode & 0o077:
        raise EngineError(
            "key_file_permissions",
            f"The {what} ({path.name}) can be read or changed by other users; "
            f"run: chmod 600 {path.name}",
        )


def read_private(path: Path, what: str) -> str:
    check_private(path, what)
    if path.stat().st_size > MAX_KEY_FILE_BYTES:
        raise EngineError("key_file_invalid", f"The {what} is too large to be a key.")
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise EngineError("key_file_invalid", f"The {what} cannot be read.") from exc


def create_private(path: Path, text: str) -> bool:
    """Write ``text`` to a new owner-only file; False if the file already exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="ascii") as fh:
        fh.write(text)
    return True
