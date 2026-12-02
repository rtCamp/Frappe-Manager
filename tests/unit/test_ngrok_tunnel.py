"""Unit tests for frappe_manager.ngrok.create_tunnel domain handling."""

from unittest.mock import MagicMock, patch

import pytest

from frappe_manager import ngrok as fm_ngrok


@pytest.fixture
def mock_forward():
    listener = MagicMock()
    listener.url.return_value = "https://my-name.ngrok-free.app"
    with (
        patch.object(fm_ngrok.ngrok, "set_auth_token"),
        patch.object(fm_ngrok.ngrok, "forward", return_value=listener) as forward,
        patch.object(fm_ngrok.signal, "signal"),
        patch.object(fm_ngrok.time, "sleep", side_effect=KeyboardInterrupt),
    ):
        yield forward


def test_create_tunnel_passes_domain(mock_forward):
    with pytest.raises(SystemExit):
        fm_ngrok.create_tunnel("mybench.localhost", "token", domain="my-name.ngrok-free.app")
    assert mock_forward.call_args.kwargs["domain"] == "my-name.ngrok-free.app"


def test_create_tunnel_without_domain_omits_it(mock_forward):
    with pytest.raises(SystemExit):
        fm_ngrok.create_tunnel("mybench.localhost", "token")
    assert "domain" not in mock_forward.call_args.kwargs


def test_create_tunnel_domain_error_hint(capsys):
    with (
        patch.object(fm_ngrok.ngrok, "set_auth_token"),
        patch.object(fm_ngrok.ngrok, "forward", side_effect=ValueError("ERR_NGROK_320")),
    ):
        fm_ngrok.create_tunnel("mybench.localhost", "token", domain="not-mine.ngrok.app")
    out = capsys.readouterr().out
    assert "ERR_NGROK_320" in out
    assert "not-mine.ngrok.app" in out
