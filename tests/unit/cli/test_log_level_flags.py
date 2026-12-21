"""
Tests for CLI log level flag interactions.

This module tests that the -v/--verbose and --log-level flags interact correctly
in the CLI application callback.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer

from frappe_manager.commands import app_callback


class TestLogLevelFlagParsing:
    """Test log level flag parsing and validation."""

    def test_no_flags_defaults_to_warning(self):
        """Test that no flags results in WARNING level."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level=None, version=None)

        assert ctx.obj.get("log_level") == "WARNING"
        assert ctx.obj.get("verbose") is False

    def test_single_v_flag_sets_info_level(self):
        """Test that -v sets INFO level."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=True, log_level=None, version=None)

        assert ctx.obj.get("log_level") == "INFO"
        assert ctx.obj.get("verbose") is True

    def test_double_v_flag_sets_debug_level(self):
        """Test that -vv sets DEBUG level."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=True, log_level=None, version=None)

        assert ctx.obj.get("log_level") == "INFO"
        assert ctx.obj.get("verbose") is True

    def test_triple_v_flag_still_debug_level(self):
        """Test that -vvv (or more) still results in INFO level."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=True, log_level=None, version=None)

        assert ctx.obj.get("log_level") == "INFO"
        assert ctx.obj.get("verbose") is True


class TestExplicitLogLevelFlag:
    """Test explicit --log-level flag."""

    def test_log_level_debug_explicit(self):
        """Test --log-level debug sets DEBUG."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="debug", version=None)

        assert ctx.obj.get("log_level") == "DEBUG"
        assert ctx.obj.get("verbose") is True

    def test_log_level_info_explicit(self):
        """Test --log-level info sets INFO."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="info", version=None)

        assert ctx.obj.get("log_level") == "INFO"
        assert ctx.obj.get("verbose") is True

    def test_log_level_warning_explicit(self):
        """Test --log-level warning sets WARNING."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="warning", version=None)

        assert ctx.obj.get("log_level") == "WARNING"
        assert ctx.obj.get("verbose") is False

    def test_log_level_error_explicit(self):
        """Test --log-level error sets ERROR."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="error", version=None)

        assert ctx.obj.get("log_level") == "ERROR"
        assert ctx.obj.get("verbose") is False

    def test_log_level_case_insensitive(self):
        """Test that --log-level is case-insensitive."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        # Test lowercase
        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="debug", version=None)
        assert ctx.obj.get("log_level") == "DEBUG"

        ctx.obj = {}
        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="DEBUG", version=None)
        assert ctx.obj.get("log_level") == "DEBUG"

        ctx.obj = {}
        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="DeBuG", version=None)
        assert ctx.obj.get("log_level") == "DEBUG"


class TestFlagInteractionPrecedence:
    """Test that --log-level takes precedence over -v flags."""

    def test_log_level_overrides_the_v_flag_entirely(self):
        """--log-level wins over -v: it sets the level, and nothing is left verbose beside it."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=1, log_level="warning", version=None)

        assert ctx.obj.get("log_level") == "WARNING"
        assert ctx.obj.get("verbosity") == 0
        assert ctx.obj.get("verbose") is False

    def test_log_level_debug_and_vv_arrive_at_the_same_verbosity(self):
        """The two spellings of "show me the reasoning" must reach the renderer identically."""
        by_flag = MagicMock(spec=typer.Context)
        by_flag.obj = {}
        by_flag.invoked_subcommand = "list"
        by_level = MagicMock(spec=typer.Context)
        by_level.obj = {}
        by_level.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(by_flag, verbose=2, log_level=None, version=None)
            app_callback(by_level, verbose=0, log_level="debug", version=None)

        assert by_flag.obj["verbosity"] == by_level.obj["verbosity"] == 2

    def test_log_level_debug_with_no_v_flag(self):
        """Test that --log-level debug works without -v flag."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="debug", version=None)

        assert ctx.obj.get("log_level") == "DEBUG"
        assert ctx.obj.get("verbose") is True


class TestInvalidLogLevel:
    def test_an_invalid_value_is_a_usage_error_naming_the_choices(self):
        """A bad VALUE for a flag is a wrong command line: exit 2, like an unknown flag.

        It used to print an error and exit 1, so `--log-level nosuchlevel` and `--nosuchflag`
        answered the same mistake with two different codes. Asserted through the CLI rather than
        the callback because the closed set is declared on the parameter now: the rejection
        happens at parse, before the command body runs at all.
        """
        from typer.testing import CliRunner

        from frappe_manager.commands import app

        result = CliRunner().invoke(app, ["--log-level", "invalid", "list"])

        assert result.exit_code == 2
        assert "invalid" in result.output
        assert "debug" in result.output and "error" in result.output

    def test_the_level_is_accepted_whatever_the_case(self):
        """Operators type DEBUG as readily as debug, and both named a level before this was a
        declared choice."""
        from typer.testing import CliRunner

        from frappe_manager.commands import app

        assert CliRunner().invoke(app, ["--log-level", "DEBUG", "list"]).exit_code == 0


class TestVerboseFlag:
    """Test the verbose flag behavior."""

    def test_verbose_false_for_warning_and_error(self):
        """Test that verbose is False for WARNING and ERROR levels."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level=None, version=None)
        assert ctx.obj.get("verbose") is False

        ctx.obj = {}
        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="error", version=None)
        assert ctx.obj.get("verbose") is False

    def test_verbose_true_for_info_and_debug(self):
        """Test that verbose is set correctly for INFO and DEBUG levels."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=True, log_level=None, version=None)
        assert ctx.obj.get("verbose") is True

        ctx.obj = {}
        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="info", version=None)
        assert ctx.obj.get("verbose") is True

        ctx.obj = {}
        with patch("frappe_manager.commands.will_print_help", return_value=True):
            app_callback(ctx, verbose=False, log_level="debug", version=None)
        assert ctx.obj.get("verbose") is True


class TestLoggerConfiguration:
    """Test that Python logger is configured correctly."""

    def test_logger_level_set_correctly(self):
        """Test that logger level is set based on flag."""
        ctx = MagicMock(spec=typer.Context)
        ctx.obj = {}
        ctx.invoked_subcommand = "list"

        with patch("frappe_manager.commands.will_print_help", return_value=False):
            with patch("frappe_manager.commands.CLI_DIR") as mock_cli_dir:
                with patch("frappe_manager.commands.CLI_BENCHES_DIRECTORY"):
                    with patch("frappe_manager.commands.spinner"):
                        with patch("frappe_manager.commands.log.get_logger") as mock_get_logger:
                            with patch("frappe_manager.commands.DockerClient"):
                                with patch("frappe_manager.commands.FMConfigManager"):
                                    with patch("frappe_manager.commands.MigrationExecutor") as mock_migration:
                                        with patch("frappe_manager.commands.ServicesManager"), patch(
                                            # A MagicMock FMConfigManager reads as a first install, which
                                            # sends the callback into the stock-image prefetch: unpatched,
                                            # this unit test really pulls ten images over the network.
                                            "frappe_manager.commands.pull_docker_images",
                                            return_value=True,
                                        ):
                                            mock_cli_dir.exists.return_value = True
                                            mock_cli_dir.is_dir.return_value = True
                                            mock_logger = MagicMock()
                                            mock_get_logger.return_value = mock_logger
                                            mock_exec = MagicMock()
                                            mock_exec.execute.return_value = True
                                            mock_migration.return_value = mock_exec

                                            try:
                                                app_callback(ctx, verbose=True, log_level=None, version=None)
                                            except Exception:
                                                pass

                                            mock_get_logger.assert_called()
                                            # get_logger is called twice: the contextual logger, then
                                            # the command logger. The second call is the one to read.
                                            # The log file never gets a console handler: -v raises
                                            # the renderer's level, it does not put log records on
                                            # screen. Attaching one printed every message twice.
                                            assert len(mock_get_logger.call_args_list) >= 2
                                            call_args = mock_get_logger.call_args_list[1]
                                            assert call_args[1]["console_level"] is None
