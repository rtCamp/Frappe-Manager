"""The database root passwords are readable only by the user who owns them.

They were written with `write_text`, which leaves the process umask -- 0644 on every host
checked, so any other account on a shared machine could read the MariaDB and Postgres root
passwords straight off disk. Compose reads them as the invoking user, so 0600 costs the
containers nothing.
"""

import stat
from pathlib import Path

from frappe_manager.utils.atomic_write import write_text_atomic


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_a_secret_is_never_group_or_world_readable(tmp_path):
    secret = tmp_path / "db_root_password.txt"
    write_text_atomic(secret, "hunter2", mode=0o600)
    assert _mode(secret) == 0o600


def test_a_rewritten_secret_does_not_inherit_a_loose_mode(tmp_path):
    """The repair path matters as much as the mint: an install from before this fix already has
    the file at 0644, and writing a new value into it must not keep that."""
    secret = tmp_path / "db_password.txt"
    secret.write_text("old")
    secret.chmod(0o644)
    write_text_atomic(secret, "new", mode=0o600)
    assert secret.read_text() == "new"
    assert _mode(secret) == 0o600
