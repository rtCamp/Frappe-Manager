"""An agent given a task opens `fmx create --help`, never the root page.

The pointer to the machine-readable surface used to live on the root help only, which is the one
page that audience has no reason to open. Every command and group carries a short form now, and
a command added later must not be the one that forgets it.
"""

import typer
from typer.testing import CliRunner

from frappe_manager.commands import app

runner = CliRunner()


def _every_command_path(command, prefix=()):
    """Each leaf command as the argv that reaches it, plus each group along the way."""
    subcommands = getattr(command, "commands", None)
    if not subcommands:
        yield list(prefix)
        return
    if prefix:
        yield list(prefix)
    for name, sub in subcommands.items():
        yield from _every_command_path(sub, (*prefix, name))


def test_every_command_page_points_an_agent_at_the_machine_readable_surface():
    cli = typer.main.get_command(app)
    paths = list(_every_command_path(cli))

    assert len(paths) > 40, "the walk must actually reach the command tree"

    missing = []
    for path in paths:
        result = runner.invoke(app, [*path, "--help"])
        if "fmx --help --json" not in result.output:
            missing.append(" ".join(path) or "<root>")

    assert not missing, f"no pointer on: {missing}"


def test_the_scoping_sentence_stays_on_the_root_page_only():
    """Advice about WHEN to reach for the skill is worth reading once a session, not once a page.

    Repeated on every page it becomes wallpaper, and wallpaper trains a reader to skip the region
    everywhere, including where it matters.
    """
    scoping = "not because one could be involved"

    def flattened(*argv: str) -> str:
        return " ".join(runner.invoke(app, [*argv, "--help"]).output.split())

    assert scoping in flattened()
    assert scoping not in flattened("create")
    assert scoping not in flattened("ssl", "add")
