"""A flag the CLI rejects bad values for must say so in `--help --json`.

Found by pointing a fresh agent at the catalogue and asking for an exhaustive flag inventory:
six closed sets were reported as free-text `string`, so a wrapper generated from the catalogue
would have accepted values the CLI refuses, which is the one failure the machine-readable
surface exists to prevent.
"""

from enum import Enum
from typing import Literal, get_args, get_origin

import typer

from frappe_manager.catalog import _schema_type
from frappe_manager.commands import app


def _every_parameter():
    cli = typer.main.get_command(app)

    def walk(command, path=()):
        for param in getattr(command, "params", []):
            yield " ".join(path) or "<root>", param
        for name, sub in getattr(command, "commands", {}).items():
            yield from walk(sub, (*path, name))

    yield from walk(cli)


def _declared_choices(param):
    descriptor = getattr(param, "type_descriptor", None)
    annotation = getattr(descriptor, "annotation", None)

    def of(candidate) -> list[str] | None:
        if get_origin(candidate) is Literal:
            return [str(arg) for arg in get_args(candidate)]
        if isinstance(candidate, type) and issubclass(candidate, Enum):
            return [str(member.value) for member in candidate]
        return None

    # `str | None`, `list[Category]` and a bare `Literal[...]` all declare the same promise; the
    # walk is one level deep because that is as deep as the CLI's annotations go.
    for candidate in (annotation, *get_args(annotation)):
        found = of(candidate) or next((of(inner) for inner in get_args(candidate) if of(inner)), None)
        if found:
            return found
    return None


def test_the_catalogue_reports_every_closed_set_the_cli_enforces():
    silent = []

    for path, param in _every_parameter():
        choices = _declared_choices(param)
        if not choices:
            continue
        schema = _schema_type(param)
        reported = schema.get("enum") or schema.get("items", {}).get("enum")
        if sorted(reported or []) != sorted(choices):
            silent.append(f"{path} {param.opts[0]}: catalogue says {schema}, CLI accepts {choices}")

    assert not silent, "closed sets missing from --help --json:\n" + "\n".join(silent)
