"""G7: `--skip-dns-check` and `--wait-for-dns` steer a DNS pre-check. Standalone always has one;
a bench run has one exactly when `--cname` names a delegation to verify, so without that the
flags still refuse rather than being dropped without a word.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer

from frappe_manager.commands.ssl.add import add_certificate
from frappe_manager.commands.ssl.bench_helpers import _refuse_broken_delegation

ADD_MODULE = "frappe_manager.commands.ssl.add"
HELPERS_MODULE = "frappe_manager.commands.ssl.bench_helpers"

BENCH = "mybench"


def _errors(output) -> list[str]:
    return [c.args[0] for c in output.display_error.call_args_list]


@pytest.fixture
def add():
    with patch(f"{ADD_MODULE}.get_output_handler") as get_output:
        output = MagicMock(name="output")
        get_output.return_value = output
        yield output


def test_skip_dns_check_on_a_bench_without_cname_is_refused(add):
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=BENCH, standalone=False, skip_dns_check=True)
    assert exc.value.exit_code == 2
    assert "--skip-dns-check" in _errors(add)[0]
    assert "--cname" in _errors(add)[0]


def test_wait_for_dns_on_a_bench_without_cname_is_refused(add):
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=BENCH, standalone=False, wait_for_dns=True)
    assert exc.value.exit_code == 2
    assert "--wait-for-dns" in _errors(add)[0]
    assert "--cname" in _errors(add)[0]


def test_skip_dns_check_with_standalone_passes_the_guard(add):
    """Negative control: paired with --standalone, neither flag is this guard's business -- the
    call must reach past it to a LATER refusal (ctx is a bare mock, so --standalone with no real
    address trips the next guard down instead of doing any real work)."""
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=None, standalone=True, skip_dns_check=True)
    assert exc.value.exit_code == 2
    assert not any("--cname" in msg for msg in _errors(add))


def test_wait_for_dns_with_standalone_passes_the_guard(add):
    with pytest.raises(typer.Exit) as exc:
        add_certificate(MagicMock(), address=None, standalone=True, wait_for_dns=True)
    assert exc.value.exit_code == 2
    assert not any("--cname" in msg for msg in _errors(add))


class TestBenchDelegationPrecheck:
    """The bench dns01 pre-check refuses a broken delegation BEFORE any ACME call, naming the
    wrong target; a correct chain prints nothing and returns."""

    def _validator(self, valid: bool, actual: str | None):
        validator = MagicMock(name="validator")
        validator.validate_cname_for_acme.return_value = MagicMock(valid=valid, actual_value=actual)
        return validator

    def test_wrong_target_is_refused_naming_it(self):
        output = MagicMock(name="output")
        with patch("frappe_manager.ssl_manager.dns_validator.DNSValidator") as cls:
            cls.return_value = self._validator(False, "delegate.example.net.")
            with pytest.raises(typer.Exit) as exc:
                _refuse_broken_delegation(output, "cn.example.com", "delegate.example.net", wait_for_dns=False)
        assert exc.value.exit_code == 1
        msg = _errors(output)[0]
        assert "_acme-challenge.cn.example.com" in msg
        assert "_acme-challenge.delegate.example.net" in msg
        assert "it points to delegate.example.net" in msg
        assert "--skip-dns-check" in msg

    def test_missing_record_is_refused_saying_so(self):
        output = MagicMock(name="output")
        with patch("frappe_manager.ssl_manager.dns_validator.DNSValidator") as cls:
            cls.return_value = self._validator(False, None)
            with pytest.raises(typer.Exit):
                _refuse_broken_delegation(output, "cn.example.com", "delegate.example.net", wait_for_dns=False)
        assert "no CNAME record exists" in _errors(output)[0]

    def test_correct_chain_passes_silently(self):
        output = MagicMock(name="output")
        with patch("frappe_manager.ssl_manager.dns_validator.DNSValidator") as cls:
            cls.return_value = self._validator(True, "_acme-challenge.delegate.example.net.")
            _refuse_broken_delegation(output, "cn.example.com", "delegate.example.net", wait_for_dns=False)
        output.display_error.assert_not_called()
        output.print.assert_not_called()
