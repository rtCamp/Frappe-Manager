"""`fmx services trusted-proxies clear` must not lose the trust config it is replacing when the
recreate it needs (the env var is fixed at container creation) fails, and `set`'s compose write
must not survive a failed recreate either -- the same guard `fmx services ports` uses, so a
retried `services start` does not keep replaying the same failing recreate.
"""

from unittest.mock import MagicMock

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.services.trusted_proxies import clear
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.site_manager.modules.realip import PROXY_CONF_FILENAME, build_proxy_realip_conf

runner = CliRunner()

_OLD_CONF = build_proxy_realip_conf(["203.0.113.0/24"], "X-Forwarded-For", recursive=True)


def _app(name, fn):
    app = typer.Typer()
    app.command(name)(fn)
    return app


def _said(result) -> str:
    text = result.output
    for ch in "│╭╮╰╯─":
        text = text.replace(ch, " ")
    return " ".join(text.split())


@pytest.fixture
def services(tmp_path):
    confd = tmp_path / "confd"
    confd.mkdir()
    (confd / PROXY_CONF_FILENAME).write_text(_OLD_CONF)

    manager = ServicesManager.__new__(ServicesManager)
    manager.proxy_storage = MagicMock()
    manager.proxy_storage.dirs.confd.host = str(confd)
    manager.compose_file_manager = MagicMock()
    manager.compose_file_manager.yml = {
        "services": {"nginx-proxy": {"environment": {"TRUST_DOWNSTREAM_PROXY": "true"}}}
    }
    manager.docker_client = MagicMock()
    manager.set_forwarded_trust_conf = MagicMock()
    manager.is_service_running = MagicMock(return_value=True)
    manager.nginx_controller = MagicMock()
    manager.nginx_controller.reload.return_value = True
    return manager, confd


def _invoke(services, monkeypatch, tmp_path):
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", tmp_path / "no-benches")
    return runner.invoke(_app("clear", clear), [], obj={"services": services})


class TestClearKeepsTheOldConfUntilRecreateSucceeds:
    def test_a_failed_recreate_restores_the_removed_conf_and_the_env(self, services, monkeypatch, tmp_path):
        manager, confd = services
        manager.docker_client.compose.up.side_effect = [
            Exception("Cannot connect to the Docker daemon"),
            None,  # the restore recreate succeeds
        ]

        result = _invoke(manager, monkeypatch, tmp_path)

        assert result.exit_code == 1
        # The conf fmx was about to delete is back, byte for byte.
        conf_path = confd / PROXY_CONF_FILENAME
        assert conf_path.exists()
        assert conf_path.read_text() == _OLD_CONF
        assert not (confd / (PROXY_CONF_FILENAME + ".bak")).exists()
        # The env var fmx was about to flip is back too.
        env = manager.compose_file_manager.yml["services"]["nginx-proxy"]["environment"]
        assert env["TRUST_DOWNSTREAM_PROXY"] == "true"
        assert manager.docker_client.compose.up.call_count == 2
        assert "fmx services restart nginx-proxy --recreate" not in _said(result)

    def test_a_success_removes_the_conf_for_good(self, services, monkeypatch, tmp_path):
        manager, confd = services
        manager.docker_client.compose.up.return_value = None

        result = _invoke(manager, monkeypatch, tmp_path)

        assert result.exit_code == 0
        conf_path = confd / PROXY_CONF_FILENAME
        assert not conf_path.exists()
        assert not (confd / (PROXY_CONF_FILENAME + ".bak")).exists()
        env = manager.compose_file_manager.yml["services"]["nginx-proxy"]["environment"]
        assert env["TRUST_DOWNSTREAM_PROXY"] == "false"

    def test_a_restore_that_also_fails_names_the_manual_fix(self, services, monkeypatch, tmp_path):
        manager, confd = services
        manager.docker_client.compose.up.side_effect = [
            Exception("Cannot connect to the Docker daemon"),
            Exception("Cannot connect to the Docker daemon"),
        ]

        result = _invoke(manager, monkeypatch, tmp_path)

        assert result.exit_code == 1
        conf_path = confd / PROXY_CONF_FILENAME
        assert conf_path.read_text() == _OLD_CONF
        assert "fmx services restart nginx-proxy --recreate" in _said(result)
