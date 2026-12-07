"""G7: `--skip-dns-check` and `--wait-for-dns` steer the DNS pre-check that only `--standalone`
mode runs -- the bench branch has no such check to skip or wait on, and `_add_bench_certificate`
takes neither parameter, so accepting them silently would drop them with no word to the operator.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer

from frappe_manager.commands.ssl.add import add_certificate

ADD_MODULE = "frappe_manager.commands.ssl.add"
BENCH = "mybench"


def _errors(output) -> list[str]:
    return [c.args[0] for c in output.display_error.call_args_list]


@pytest.fixture
def add():
    with patch(f"{ADD_MODULE}.get_output_handler") as get_output:
        output = MagicMock(name="output")
        get_output.return_value = output
        yield output


def test_skip_dns_check_without_standalone_is_refused(add):
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=BENCH, standalone=False, skip_dns_check=True)

    assert exc.value.exit_code == 2
    assert "--skip-dns-check" in _errors(add)[0]
    assert "--standalone only" in _errors(add)[0]


def test_wait_for_dns_without_standalone_is_refused(add):
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=BENCH, standalone=False, wait_for_dns=True)

    assert exc.value.exit_code == 2
    assert "--wait-for-dns" in _errors(add)[0]
    assert "--standalone only" in _errors(add)[0]


def test_skip_dns_check_with_standalone_passes_the_guard(add):
    """Negative control: paired with --standalone, neither flag is this guard's business -- the
    call must reach past it to a LATER refusal (ctx is a bare mock, so --standalone with no real
    address trips the next guard down instead of doing any real work)."""
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=None, standalone=True, skip_dns_check=True)

    assert exc.value.exit_code == 2
    assert not any("--standalone only" in msg for msg in _errors(add))


def test_wait_for_dns_with_standalone_passes_the_guard(add):
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=None, standalone=True, wait_for_dns=True)

    assert exc.value.exit_code == 2
    assert not any("--standalone only" in msg for msg in _errors(add))
