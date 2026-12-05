"""K4: `--no-color` must pick the colourless `mono` theme regardless of the configured one --
rich's own `NO_COLOR` env handling is a separate, already-trusted mechanism; this is fm's OWN
decision of which theme to apply.
"""

import sys
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

from typer.testing import CliRunner

from frappe_manager.commands import app
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager.base import OutputHandler

FM_VERSION = "0.99.0"


@contextmanager
def _nullcontext(*_args, **_kwargs):
    yield


def _run(tmp_path, monkeypatch, *, no_color: bool):
    cli_dir = tmp_path / "fm"
    (cli_dir / "sites").mkdir(parents=True)
    (cli_dir / "fm_config.toml").touch()

    output = MagicMock(spec=OutputHandler)
    config = MagicMock(name="fm_config_manager")
    config.get_system_migration_version.return_value = Version(FM_VERSION)
    config.logs.file_level = "DEBUG"
    config.output.theme = "default"
    config.output.colors = None
    config.output.style = "box"

    docker_client = MagicMock(name="DockerClient")
    docker_client.return_value.server_running.return_value = True
    fm_config_cls = MagicMock(name="FMConfigManager")
    fm_config_cls.import_from_toml.return_value = config

    apply_theme = MagicMock(name="apply_output_theme")

    monkeypatch.setattr(sys, "argv", ["fm", "--no-color", "list"] if no_color else ["fm", "list"])
    with ExitStack() as stack:
        p = stack.enter_context
        p(patch("frappe_manager.commands.CLI_DIR", cli_dir))
        p(patch("frappe_manager.commands.CLI_BENCHES_DIRECTORY", cli_dir / "sites"))
        p(patch("frappe_manager.commands.CLI_FM_CONFIG_PATH", cli_dir / "fm_config.toml"))
        p(patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", cli_dir / "sites"))
        p(patch("frappe_manager.commands.spinner", _nullcontext))
        p(patch("frappe_manager.commands.DockerClient", docker_client))
        p(patch("frappe_manager.commands.FMConfigManager", fm_config_cls))
        p(patch("frappe_manager.commands.SinkOutputHandler", lambda *a, **k: output))
        p(patch("frappe_manager.commands.get_current_fm_version", return_value=FM_VERSION))
        p(patch("frappe_manager.commands.pull_docker_images", return_value=True))
        p(patch("frappe_manager.commands.stock_images_missing", return_value=False))
        p(patch("frappe_manager.commands.ServicesManager", MagicMock()))
        p(patch("frappe_manager.output_manager.theme.apply_output_theme", apply_theme))
        CliRunner().invoke(app, ["--no-color", "list"] if no_color else ["list"])
    return apply_theme


def test_no_color_selects_the_mono_theme_over_the_configured_one(tmp_path, monkeypatch):
    apply_theme = _run(tmp_path, monkeypatch, no_color=True)

    apply_theme.assert_called_once_with("mono", None)


def test_without_the_flag_the_configured_theme_is_used(tmp_path, monkeypatch):
    apply_theme = _run(tmp_path, monkeypatch, no_color=False)

    apply_theme.assert_called_once_with("default", None)
