"""Writing a file without truncating the only copy before the replacement is ready.

`open(path, "w")` truncates before a single byte of the new content lands, so a serialisation
error, a full disk, or a Ctrl-C (a BaseException, which no `except Exception` catches) leaves the
ONLY copy on disk empty or partial. `common_site_config.json` and `site_config.json` are read as
authoritative by every container in a bench -- frappe, workers, socketio, schedule -- so a
truncated file at the real path takes the whole bench down with nothing to restore from, and
nothing in fm reports an error.

The fix, used first by `toml_document.save_text` and duplicated by hand in `commands/update.py`:
write the new content to a temp file in the SAME directory as the target, fsync it, then
`os.replace` it onto the target. `os.replace` is atomic only within one filesystem, which is why
the temp file cannot go in a system temp dir -- a reader always sees either the old file whole or
the new one whole, never a partial one. This is the one copy of that primitive; every writer of a
file something else reads back as authoritative goes through it rather than re-deriving it.
"""

import os
import tempfile
from pathlib import Path


def write_text_atomic(path: Path, text: str, *, mode: int | None = None) -> None:
    """Write `text` to `path` atomically.

    `mode`, given, is the permission bits the replacement ends up with, set via `chmod` on the temp
    file BEFORE anything is written to it -- chmod'ing after the fact leaves secrets briefly
    readable at the process umask. Left `None`, the temp file is chmod'd to match `path`'s current
    mode when `path` already exists, so routing a write through here does not silently tighten or
    loosen permissions a running container already relies on; a brand-new `path` keeps mkstemp's
    own 0600 default.

    Raises and leaves `path` untouched on any failure, including a `BaseException` such as
    `KeyboardInterrupt`: the temp file is unlinked and `path` is never touched before `os.replace`.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp)
    try:
        if mode is not None:
            os.chmod(tmp_path, mode)
        elif path.exists():
            os.chmod(tmp_path, path.stat().st_mode & 0o777)
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
