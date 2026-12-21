"""`fmx services ports` must leave everything exactly where it found it when the recreate it asks
for fails.

Before this guard, a failed `compose up` left `fm_config.toml` and `docker-compose.yml` already
naming the NEW (still-conflicting) ports while the proxy kept running on the old ones, so every
later `services start`/create reconciled compose from that file and replayed the same failing
recreate forever.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.services.ports import ports
from frappe_manager.metadata_manager import FMConfigManager, FMProxyConfig
from frappe_manager.services_manager.services import ServicesManager

runner = CliRunner()


def _app():
    app = typer.Typer()
    app.command("ports")(ports)
    return app


def _said(result) -> str:
    """Flatten rich's bordered panel so a long message is one matchable line."""
    text = result.output
    for ch in "│╭╮╰╯─":
        text = text.replace(ch, " ")
    return " ".join(text.split())


@pytest.fixture
def fm_config():
    config = MagicMock()
    config.proxy = FMProxyConfig(http_port=80, https_port=443, bind=None)
    return config


@pytest.fixture
def services(tmp_path):
    manager = ServicesManager.__new__(ServicesManager)
    manager.compose_path = tmp_path / "docker-compose.yml"
    manager.compose_path.write_text("services: {}")
    manager.compose_file_manager = MagicMock()
    manager.compose_file_manager.yml = {"services": {"nginx-proxy": {"ports": ["80:80", "443:443"]}}}
    manager.docker_client = MagicMock()
    manager.set_forwarded_trust_conf = MagicMock()
    return manager


def _invoke(services, fm_config, http=8080, https=8443):
    with patch.object(FMConfigManager, "import_from_toml", return_value=fm_config):
        return runner.invoke(
            _app(),
            ["--http", str(http), "--https", str(https), "--yes"],
            obj={"services": services},
        )


def test_a_conflict_keeps_the_old_ports_and_recreates_on_them(services, fm_config):
    services.docker_client.compose.up.side_effect = [
        Exception("Bind for 0.0.0.0:8080 failed: port is already allocated"),
        None,  # the restore recreate, on the old ports, succeeds
    ]

    result = _invoke(services, fm_config)

    assert result.exit_code == 1
    # fm_config.toml: unchanged.
    assert (fm_config.proxy.http_port, fm_config.proxy.https_port, fm_config.proxy.bind) == (80, 443, None)
    # docker-compose.yml: unchanged.
    assert services.compose_file_manager.yml["services"]["nginx-proxy"]["ports"] == ["80:80", "443:443"]
    # Recreated once on the new (failing) ports, then once more on the restored old ports.
    assert services.docker_client.compose.up.call_count == 2
    assert services.docker_client.compose.up.call_args_list[1].kwargs["force_recreate"] is True
    said = _said(result)
    assert "8080" in said  # names the conflicting port
    assert "Kept ports 80 (http) and 443 (https)" in said
    assert "the proxy was recreated on the old setting" in said


def test_a_success_records_the_new_ports(services, fm_config):
    services.docker_client.compose.up.return_value = None

    result = _invoke(services, fm_config)

    assert result.exit_code == 0
    assert (fm_config.proxy.http_port, fm_config.proxy.https_port) == (8080, 8443)
    assert services.compose_file_manager.yml["services"]["nginx-proxy"]["ports"] == ["8080:80", "8443:443"]
    assert services.docker_client.compose.up.call_count == 1


def test_a_restore_that_also_fails_names_the_manual_fix(services, fm_config):
    services.docker_client.compose.up.side_effect = [
        Exception("Bind for 0.0.0.0:8080 failed: port is already allocated"),
        Exception("Cannot connect to the Docker daemon"),
    ]

    result = _invoke(services, fm_config)

    assert result.exit_code == 1
    # Still rolled back on disk, even though bringing the proxy back up failed too.
    assert (fm_config.proxy.http_port, fm_config.proxy.https_port) == (80, 443)
    assert services.compose_file_manager.yml["services"]["nginx-proxy"]["ports"] == ["80:80", "443:443"]
    said = _said(result)
    assert "fmx services restart nginx-proxy --recreate" in said


# ----------------------------------- A4: no stack yet, so this only ever writes the setting


def test_before_any_install_it_only_records_the_setting(fm_config):
    """A4: a bare host has no `services` object (and no compose file) to recreate -- the whole
    job is writing fm_config.toml, so the first install can run on these ports afterwards."""
    with patch.object(FMConfigManager, "import_from_toml", return_value=fm_config):
        result = runner.invoke(
            _app(),
            ["--http", "8080", "--https", "8443"],
            obj={"services": None},
        )

    assert result.exit_code == 0
    assert "Recorded" in _said(result)
    assert (fm_config.proxy.http_port, fm_config.proxy.https_port) == (8080, 8443)
    fm_config.export_to_toml.assert_called_once()


def test_before_any_install_it_recreates_nothing(fm_config):
    """Negative control for the same case: nothing is asked to come up, because there is no
    stack yet to recreate."""
    with patch.object(FMConfigManager, "import_from_toml", return_value=fm_config):
        result = runner.invoke(
            _app(),
            ["--http", "8080", "--https", "8443"],
            obj={"services": None},
        )

    assert result.exit_code == 0
    assert "No global services yet" in _said(result)
