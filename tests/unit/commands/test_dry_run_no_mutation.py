"""`--dry-run` must change nothing, per the CLI flag vocabulary -- but `app_callback` runs
BEFORE any command body and cannot read the subcommand's own `--dry-run` (Click has not parsed
it yet). Measured live: `fmx prune nope --dry-run` on a never-installed host minted real DB
secrets, wrote the services compose and data dirs, printed "Created global services mariadb,
postgres, nginx-proxy", and left `fm_nginx-proxy` running -- all before the bench-not-found
error. `services migrate --dry-run`/`services prune --dry-run` carry the same bug: at the root
group `ctx.invoked_subcommand` is "services" either way, never "migrate", so
`entrypoint_checks(start=invoked_command != "migrate")` always resolved `start=True` for both.

`asked_for_dry_run` (commands/gating.py) reads argv instead, the same seam `asked_for_json_result`
already uses for the identical reason. `DRY_RUN_PLAN_COMMANDS` (frappe_manager/__init__.py) names
every command the fix applies to; `delete` and `self uninstall` are deliberately absent -- their
`--dry-run` was already correct via `tolerates_broken_host` (`BrokenHostCommand`/`BrokenHostGroup`),
and this suite pins that they stay that way.

Everything is mocked at its seam: no docker, no network, no real `~/frappe`. `ServicesManager`'s
`.path`/`.compose_path` are real (unmocked) `Path` objects so "never installed" vs "installed but
stopped" is driven by real filesystem state, not a flag standing in for it.
"""

import sys
from contextlib import ExitStack, contextmanager
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from frappe_manager import DRY_RUN_PLAN_COMMANDS
from frappe_manager.commands import app
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager.base import OutputHandler

FMX_VERSION = "0.99.0"

APPROVED_LINE = (
    "fmx's shared services (mariadb, postgres, nginx-proxy) aren't installed on this host; "
    "a real run would create them first"
)


@contextmanager
def _nullcontext(*_args, **_kwargs):
    yield


def _argv(full_command_path: str) -> list[str]:
    """"services migrate" -> ["services", "migrate", "--dry-run"]."""
    return [*full_command_path.split(" "), "--dry-run"]


class Harness:
    """The real `app` driven through Click; `services_installed` picks which state the mocked
    `ServicesManager.path`/`.compose_path` report to `entrypoint_checks`'s own "not installed" test."""

    def __init__(self, tmp_path, monkeypatch, *, services_installed: bool):
        self.monkeypatch = monkeypatch
        self.cli_dir = tmp_path / "fm"
        self.benches_dir = self.cli_dir / "sites"
        self.benches_dir.mkdir(parents=True)
        # Deliberately NOT created: its absence is what would normally arm the prefetch/seeding.
        self.fm_config_path = self.cli_dir / "fm_config.toml"

        self.output = MagicMock(spec=OutputHandler)
        # A spec'd MagicMock answers truthy for the property, which would route the bare-host
        # early exit down its --json branch; the real handler defaults False.
        self.output.wants_structured_data = False
        self.config = MagicMock(name="fm_config_manager")
        self.config.get_system_migration_version.return_value = Version(FMX_VERSION)
        self.config.logs.file_level = "DEBUG"

        self.pull = MagicMock(name="pull_docker_images", return_value=True)
        self.images_missing = MagicMock(name="missing_stock_images", return_value=["mariadb:11.8"])

        services_dir = self.cli_dir / "services"
        if services_installed:
            services_dir.mkdir(parents=True)
            (services_dir / "docker-compose.yml").write_text("services: {}\n")

        self.services_manager_cls = MagicMock(name="ServicesManager")
        self.services = self.services_manager_cls.return_value
        self.services.path = services_dir
        self.services.compose_path = services_dir / "docker-compose.yml"

    def invoke(self, argv):
        self.monkeypatch.setattr(sys, "argv", ["fm", *argv])
        return CliRunner().invoke(app, argv)


@contextmanager
def cli_env(tmp_path, monkeypatch, *, services_installed: bool):
    harness = Harness(tmp_path, monkeypatch, services_installed=services_installed)

    docker_client = MagicMock(name="DockerClient")
    docker_client.return_value.server_running.return_value = True

    fm_config_cls = MagicMock(name="FMConfigManager")
    fm_config_cls.import_from_toml.return_value = harness.config

    logging_handler_cls = MagicMock(name="SinkOutputHandler")
    logging_handler_cls.return_value = harness.output

    with ExitStack() as stack:
        p = stack.enter_context
        p(patch("frappe_manager.commands.CLI_DIR", harness.cli_dir))
        p(patch("frappe_manager.commands.CLI_BENCHES_DIRECTORY", harness.benches_dir))
        p(patch("frappe_manager.commands.CLI_FM_CONFIG_PATH", harness.fm_config_path))
        p(patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", harness.benches_dir))
        p(patch("frappe_manager.commands.spinner", _nullcontext))
        p(patch("frappe_manager.commands.DockerClient", docker_client))
        p(patch("frappe_manager.commands.FMConfigManager", fm_config_cls))
        p(patch("frappe_manager.commands.SinkOutputHandler", logging_handler_cls))
        p(patch("frappe_manager.commands.get_current_fm_version", return_value=FMX_VERSION))
        p(patch("frappe_manager.commands.pull_docker_images", harness.pull))
        p(patch("frappe_manager.commands.missing_stock_images", harness.images_missing))
        p(patch("frappe_manager.commands.ServicesManager", harness.services_manager_cls))
        p(patch("frappe_manager.commands.MigrationExecutor", MagicMock(name="MigrationExecutor")))
        yield harness


class TestEntrypointChecksNeverRuns:
    """The DECISION half (R21): every `DRY_RUN_PLAN_COMMANDS` member skips `entrypoint_checks`
    outright on an INSTALLED-but-stopped host -- never reached because it short-circuited early,
    but a deliberate skip. The real effect (no mutation on a live host) is the e2e case's job."""

    @pytest.mark.parametrize("full_command", sorted(DRY_RUN_PLAN_COMMANDS))
    def test_dry_run_skips_entrypoint_checks(self, tmp_path, monkeypatch, full_command):
        with cli_env(tmp_path, monkeypatch, services_installed=True) as cli:
            cli.invoke(_argv(full_command))

            cli.services.entrypoint_checks.assert_not_called()

    @pytest.mark.parametrize("full_command", sorted(DRY_RUN_PLAN_COMMANDS))
    def test_dry_run_skips_entrypoint_checks_on_a_never_installed_host_too(
        self, tmp_path, monkeypatch, full_command
    ):
        with cli_env(tmp_path, monkeypatch, services_installed=False) as cli:
            cli.invoke(_argv(full_command))

            cli.services.entrypoint_checks.assert_not_called()


# These never reach the `entrypoint_checks` gate at all (`tolerates_broken_host` via
# `BrokenHostCommand`/`BrokenHostGroup`), so they never print this line: a teardown has to run on
# a host whose services are already gone, and prints its own plan instead.
SKIPS_THE_GATE_ENTIRELY = {"ssl ca remove", "delete", "self uninstall"}


class TestNeverInstalledHostPrintsThePlanOnlyMessage:
    """The line a plan prints when the host has no services to plan against."""

    @pytest.mark.parametrize("full_command", sorted(DRY_RUN_PLAN_COMMANDS - SKIPS_THE_GATE_ENTIRELY))
    def test_prints_the_approved_line_and_exits_0(self, tmp_path, monkeypatch, full_command):
        with cli_env(tmp_path, monkeypatch, services_installed=False) as cli:
            result = cli.invoke(_argv(full_command))

            cli.output.print.assert_called_once_with(APPROVED_LINE, emoji_code="")
            assert result.exit_code == 0

    @pytest.mark.parametrize("full_command", sorted(DRY_RUN_PLAN_COMMANDS - SKIPS_THE_GATE_ENTIRELY))
    def test_a_json_run_answers_a_plan_document_instead(self, tmp_path, monkeypatch, full_command):
        """A --json caller gets the envelope, never prose-on-stderr with an empty stdout: the
        shape the pytest gate's first CI run caught on a bare runner."""
        with cli_env(tmp_path, monkeypatch, services_installed=False) as cli:
            cli.output.wants_structured_data = True
            result = cli.invoke([*_argv(full_command), "--json"])

            cli.output.print.assert_not_called()
            document = cli.output.print_data.call_args.args[0]
            assert document["kind"] == "plan"
            assert document["status"] == "not_installed"
            assert result.exit_code == 0

    @pytest.mark.parametrize("full_command", sorted(DRY_RUN_PLAN_COMMANDS - SKIPS_THE_GATE_ENTIRELY))
    def test_an_installed_but_stopped_host_does_not_print_it(self, tmp_path, monkeypatch, full_command):
        """Stopped is not "never installed": the plan-only promise is kept by never calling
        `entrypoint_checks` (tested above), not by printing a substitute message here."""
        with cli_env(tmp_path, monkeypatch, services_installed=True) as cli:
            cli.invoke(_argv(full_command))

            cli.output.print.assert_not_called()


class TestPrefetchIsSkipped:
    @pytest.mark.parametrize("full_command", sorted(DRY_RUN_PLAN_COMMANDS - SKIPS_THE_GATE_ENTIRELY))
    def test_dry_run_never_checks_or_pulls_stock_images(self, tmp_path, monkeypatch, full_command):
        with cli_env(tmp_path, monkeypatch, services_installed=True) as cli:
            cli.invoke(_argv(full_command))

            cli.images_missing.assert_not_called()
            cli.pull.assert_not_called()


class TestDeleteDryRunIsUnaffected:
    """Regression guard (B-report said this was broken once; it was not): `delete --dry-run`
    was already correct via `BrokenHostCommand`, and stays off `DRY_RUN_PLAN_COMMANDS` on purpose."""

    def test_delete_dry_run_never_calls_entrypoint_checks(self, tmp_path, monkeypatch):
        with cli_env(tmp_path, monkeypatch, services_installed=False) as cli:
            cli.invoke(["delete", "mybench.localhost", "--dry-run"])

            cli.services.entrypoint_checks.assert_not_called()

    def test_delete_dry_run_does_not_print_the_services_message(self, tmp_path, monkeypatch):
        """`delete` has its own "nothing deleted" messaging; the services-not-installed line
        belongs only to the commands in `DRY_RUN_PLAN_COMMANDS`, which `delete` is not one of."""
        with cli_env(tmp_path, monkeypatch, services_installed=False) as cli:
            cli.invoke(["delete", "mybench.localhost", "--dry-run"])

            for call in cli.output.print.call_args_list:
                assert call.args[0] != APPROVED_LINE

    def test_delete_dry_run_skips_the_prefetch_same_as_before(self, tmp_path, monkeypatch):
        with cli_env(tmp_path, monkeypatch, services_installed=False) as cli:
            cli.invoke(["delete", "mybench.localhost", "--dry-run"])

            cli.images_missing.assert_not_called()


class TestMigrationGateNeverPromptsUnderDryRun:
    """B238: `update --dry-run`/`create --dry-run` on a host whose global services need
    migration must never prompt. The narrower fix (skip `should_check_migration` only when a
    dry run is in progress, not whitelisting `update` outright) leaves a REAL `fmx update` on an
    unmigrated host still refused -- `test_real_run_still_prompts` below pins that half."""

    @pytest.mark.parametrize("command", ["update", "create"])
    def test_dry_run_never_prompts_for_a_pending_migration(self, tmp_path, monkeypatch, command):
        with cli_env(tmp_path, monkeypatch, services_installed=True) as cli:
            cli.config.get_system_migration_version.return_value = Version("0.1.0")

            cli.invoke([command, "--dry-run"])

            cli.output.prompt_ask.assert_not_called()

    @pytest.mark.parametrize("command", ["update", "create"])
    def test_real_run_still_prompts(self, tmp_path, monkeypatch, command):
        """The gate must not be weakened for a real run: whitelisting `update`/`create` in
        `MIGRATION_CHECK_WHITELIST_COMMANDS` would have exempted every invocation, not just the
        dry run. `output` is a plain mock here, so `prompt_ask`'s default return is never the
        string "update" -- the gate's own "skip" branch then refuses with exit 1, which is only
        reachable if the gate ran `prompt_ask` at all. A dummy bench positional keeps click from
        treating a bare `update`/`create` (both `no_args_is_help`) as a help request, which would
        skip `app_callback`'s own body before ever reaching the gate.
        """
        with cli_env(tmp_path, monkeypatch, services_installed=True) as cli:
            cli.config.get_system_migration_version.return_value = Version("0.1.0")

            result = cli.invoke([command, "dummybench.localhost"])

            assert result.exit_code == 1
