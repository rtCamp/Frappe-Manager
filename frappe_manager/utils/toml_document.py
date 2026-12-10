"""Writing a config file without throwing away what the reader wrote in it.

`export_to_toml` used to build a fresh `tomlkit.document()` from the model and overwrite the file,
so every comment in it was lost on the next save. The migration that carefully preserved comments
with a tomlkit round-trip had them deleted moments later by `set_bench_migration_version`, which
stamps the version through the model.

Applying the model onto the document already on disk keeps comments, key order and quote style,
while still making the file say exactly what the model says. The pruning half is what makes that
true: a key the model no longer produces is deleted, so retired keys and removed tables still
disappear, which is what the whole-file overwrite achieved by accident.
"""

from collections.abc import Mapping
from enum import Enum
from pathlib import Path
from typing import Any

import tomlkit
from tomlkit import TOMLDocument
from tomlkit.exceptions import TOMLKitError

from frappe_manager.utils.atomic_write import write_text_atomic


def load_or_new(path: Path) -> TOMLDocument:
    """The document at `path`, or an empty one when it is missing or unreadable.

    A file that no longer parses must not block writes: the previous implementation overwrote
    whatever was there, and refusing to save because of an unrelated syntax error somewhere in the
    file would be a worse failure than losing its comments.
    """
    try:
        return tomlkit.parse(path.read_text())
    except (OSError, ValueError, TOMLKitError):
        return tomlkit.document()


def _toml_safe(value: Any) -> Any:
    """`value`, with any Enum member replaced by its `.value`, recursing only into a plain
    `dict`/`list` (what `model_dump()` produces) -- never into an already-built tomlkit object
    (`Table`, `AoT`, `Array`, an `Item` straight off a parsed document, ...), which is TOML-safe
    by construction and must keep its own identity untouched.

    tomlkit 0.15.3 stopped unwrapping a `(str, Enum)` member on assignment, writing its Python
    repr ("ClassName.member") instead of the plain string it mixes in -- which made every bench
    a 0.20.0 install wrote unreadable to 1.0.0. This normalisation is why that version is safe
    to take and why no upper pin guards it. `apply` is the one place an ordinary config save
    hands a freshly `model_dump()`-ed value to tomlkit, so normalising here protects every
    Enum-typed field a model writes through it, not only the ones a reader also happens to accept
    back (`coerce_enum_repr`, `utils/config_keys.py`). A value already built by hand into a tomlkit
    document (`[[ssl.certificates]]`, a DNS provider's `get_toml_doc()`) never reaches `apply`
    through this path and carries its own fix at the point it is built.
    """
    if isinstance(value, Enum):
        return value.value
    if type(value) is dict:
        return {k: _toml_safe(v) for k, v in value.items()}
    if type(value) is list:
        return [_toml_safe(v) for v in value]
    return value


def apply(doc: Any, desired: Mapping[str, Any], *, keep: frozenset[str] = frozenset()) -> None:
    """Make `doc` say exactly what `desired` says, in place, preserving everything else.

    Recurses into tables so a comment inside one survives a change to its neighbour. Anything that
    is not a mapping, notably the `[[ssl.certificates]]` array, is replaced wholesale: its entries
    are positional, so there is no stable identity to merge a comment against.

    `keep` names top-level keys fm READS as input but never writes back. Without it the prune below
    deletes them: a `[[apps]]` array that `fm bake --config` persisted, or an `admin_pass` recorded
    by an older fm, survived exactly one command and then vanished on an unrelated save. Keys in
    `keep` are left alone when present and never synthesised when absent.
    """
    for key in [key for key in doc if key not in desired and key not in keep]:
        del doc[key]

    for key, value in desired.items():
        current = doc.get(key)
        if isinstance(value, Mapping) and isinstance(current, Mapping):
            apply(current, value)
        else:
            doc[key] = _toml_safe(value)


def save_text(path: Path, text: str) -> None:
    """Write `text` to `path` atomically, at mode 0600.

    Mode 0600 rather than `write_text_atomic`'s default of matching whatever is already there:
    mkstemp creates the temp file 0600 regardless, so matching the existing mode would mean an
    extra `chmod` widening it right back open, and every TOML file here carries a secret (DNS
    tokens, GitHub token, basic-auth password) that must never be briefly readable at the process
    umask the way the old `write_text` calls left real hosts sitting at 664 with a Cloudflare
    token in the file. Every config writer goes through here for that reason.
    """
    write_text_atomic(path, text, mode=0o600)


def save(path: Path, doc: TOMLDocument) -> None:
    """Serialise `doc` and write it to `path` atomically, at mode 0600.

    Serialising first matters: it happens while nothing has been touched, so a `tomlkit` failure
    cannot leave the file damaged.
    """
    save_text(path, tomlkit.dumps(doc))
