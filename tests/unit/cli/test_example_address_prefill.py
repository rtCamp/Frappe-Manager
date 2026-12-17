"""`fmx <cmd> --help` fills its examples from the address already on the command line.

The examples panel is a copy target: a line naming `mybench` when the operator typed `lc1` has
to be hand-edited before it runs. `frappe_manager/utils/example_vars.py` resolves the two halves
of the address separately -- joining them would render `lc1/shop.localhost/shop.example.com` on
an example that carries its own site part, which copies into a failure.

Driven through `sys.argv`, because that is the only place the value exists at render time:
`--help` is eager, so Click exits before the address is parsed into `ctx.params`.
"""

from unittest.mock import patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.shell import shell
from frappe_manager.utils.example_vars import DEFAULT_BENCHNAME, DEFAULT_SITENAME

runner = CliRunner()


@pytest.fixture
def benches(tmp_path):
    """One bench on disk recording a site that is not named after it."""
    root = tmp_path / "benches"
    (root / "lc1").mkdir(parents=True)
    (root / "lc1" / "bench_config.toml").write_text(
        'name = "lc1"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'
        '\n[sites."lc1.localhost"]\n'
    )
    with patch("frappe_manager.CLI_BENCHES_DIRECTORY", root):
        yield root


def _help(argv: list[str]) -> str:
    app = typer.Typer()
    app.command()(shell)
    with patch("sys.argv", ["fmx", *argv, "--help"]):
        result = runner.invoke(app, [*argv, "--help"])
    return result.output


def test_a_typed_bench_and_site_fill_both_halves_of_every_example():
    out = _help(["lc1/qa.localhost"])
    assert "lc1/qa.localhost --bench-console" in out
    assert DEFAULT_BENCHNAME not in out
    assert DEFAULT_SITENAME not in out


def test_a_bench_only_address_keeps_bench_only_examples_bench_only():
    out = _help(["lc1/qa.localhost"])
    assert "fmx shell lc1 --ssh-agent" in out or "lc1 --ssh-agent" in out
    assert "lc1/qa.localhost --ssh-agent" not in out


def test_a_bench_with_no_site_typed_uses_the_site_that_bench_serves(benches):
    out = _help(["lc1"])
    assert "lc1/lc1.localhost --bench-console" in out
    assert DEFAULT_SITENAME not in out


def test_an_unrecorded_bench_keeps_the_placeholder_site(benches):
    """No validation on the help path: the typed name is echoed, the site half falls back."""
    out = _help(["nope"])
    assert f"nope/{DEFAULT_SITENAME} --bench-console" in out


def test_without_an_address_the_examples_read_as_the_generated_docs_do():
    out = _help([])
    assert f"{DEFAULT_BENCHNAME}/{DEFAULT_SITENAME} --bench-console" in out
