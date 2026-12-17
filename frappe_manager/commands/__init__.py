import builtins
import os
import secrets
import shutil
import sys
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Any, List, Literal, Optional, cast

import typer
from typer_examples import ExamplesConfig, configure, install

from frappe_manager import (
    CLI_BENCH_CONFIG_FILE_NAME,
    CLI_BENCHES_DIRECTORY,
    CLI_DIR,
    CLI_FM_CONFIG_PATH,
    DEFAULT_EXTENSIONS,
    DRY_RUN_PLAN_COMMANDS,
    MIGRATION_COMMANDS,
    OBSERVE_ONLY_COMMANDS,
    PRE_INSTALL_COMMANDS,
    STABLE_APP_BRANCH_MAPPING_LIST,
    STOCK_IMAGE_PREFETCH_SKIP_COMMANDS,
    EnableDisableOptionsEnum,
    EventStreamFormat,
    ProgressMode,
)
from frappe_manager.commands.gating import (
    BrokenHostCommand,
    FMCommand,
    FMGroup,
    asked_for_dry_run,
    asked_for_json_result,
    command_args,
    command_path,
    tolerates_broken_host,
    will_print_help,
)
from frappe_manager.commands.self import self_app
from frappe_manager.commands.services import services_app
from frappe_manager.commands.ssl import ssl_app
from frappe_manager.docker import ComposeFile, DockerClient
from frappe_manager.exceptions import DockerUnreachableError, NonInteractiveError
from frappe_manager.logger import log, set_context
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.migration_manager.bench_migration_state import (
    bench_needs_migration,
    get_bench_migration_version,
    set_bench_migration_version,
)
from frappe_manager.migration_manager.migration_executor import MigrationExecutor
from frappe_manager.migration_manager.version import Version
from frappe_manager.output_manager import OutputHandler, blocks, get_global_output_handler, spinner, temporary_stop
from frappe_manager.output_manager.sink_handler import SinkOutputHandler
from frappe_manager.output_manager.sinks import EventSink, FileSink
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.services_manager.services_exceptions import ServicesNotCreated
from frappe_manager.site_manager.bench_config import AppConfig, BenchConfig, FMBenchEnvType, RestartPolicyEnum
from frappe_manager.site_manager.bench_service import BenchService
from frappe_manager.site_manager.domain_conflict import DomainConflictError, validate_domains_unique
from frappe_manager.site_manager.exceptions import BenchNotRunning
from frappe_manager.site_manager.modules.app_cloner import AppCloner
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.callbacks import (
    alias_domains_validation_callback,
    apps_list_validation_callback,
    code_command_extensions_callback,
    create_command_sitename_callback,
    sitename_callback,
    sites_autocompletion_callback,
    version_callback,
)
from frappe_manager.utils.docker import is_current_user_in_group
from frappe_manager.utils.example_vars import example_benchname, example_sitename
from frappe_manager.utils.helpers import get_current_fm_version, redact_argv
from frappe_manager.utils.site import missing_stock_images, pull_docker_images, validate_sitename


def get_bench_arg_from_context(ctx: typer.Context) -> str | None:
    """
    Extract bench/site name from command context.
    Commands use different parameter names (benchname, sitename, bench_name).

    Only useful on a *subcommand* context. On the group context built for ``app_callback``
    Click populates ``ctx.params`` with the group's own options only, so this returns None
    there and the caller falls back to :func:`get_bench_arg_from_args`.
    """
    return ctx.params.get("benchname") or ctx.params.get("sitename") or ctx.params.get("bench_name")


def get_bench_arg_from_args(args: "builtins.list[str]") -> str | None:
    """The bench/site name among a command's own arguments.

    ``app_callback`` is a group callback: Click resolves the subcommand and builds its context
    only after the callback returns, so the subcommand's ``benchname`` parameter does not exist
    yet. ``args`` is what the root group recorded (:func:`gating.command_args`) -- everything
    after the resolved command, with fm's global options already parsed off by Click.

    The first token wins unless it is a flag or a filesystem path. Anything more clever would
    need the subcommand's own parser; a missed name only means the callback gate stays quiet,
    because every bench command still re-checks via ``check_bench_migration_required``.
    """
    for token in args:
        if token.startswith(("-", "/", "~")):
            break
        # The bench half only: this feeds `CLI_BENCHES_DIRECTORY / bench_arg` below, and a
        # `bench/site` address would silently become a nested non-existent path, taking the
        # migration gate quiet with it.
        return token.split("/", 1)[0]

    return None


def check_bench_migration_required(bench_name: str | None) -> None:
    from frappe_manager.migration_manager.bench_migration_state import bench_needs_migration

    if not bench_name:
        return

    bench_path = CLI_BENCHES_DIRECTORY / bench_name

    # A DIRECTORY is not a bench: without its config the version probe reads 0.0.0 and this
    # demanded `fm migrate` for something that was never created. The caller's own bench load
    # raises `BenchConfigNotFoundError`, which names the file and the recovery. Same guard as the
    # callback gate in `app_callback`.
    if not (bench_path / CLI_BENCH_CONFIG_FILE_NAME).exists():
        return

    current_version = Version(get_current_fm_version())

    if bench_needs_migration(bench_path, current_version):
        output = get_global_output_handler()
        output.stop()

        bench_path = CLI_BENCHES_DIRECTORY / bench_name
        from frappe_manager.migration_manager.bench_migration_state import get_bench_migration_version

        bench_version = get_bench_migration_version(bench_path)
        fm_version = Version(get_current_fm_version())
        if output.wants_structured_data:
            # A refusal IS the answer to a `--json` run. Printing the guidance for a person and
            # raising typer.Exit left the machine caller with an empty stdout and, until the
            # runner honoured click's returned code, an exit status of 0 as well.
            from frappe_manager.exceptions import MigrationRequiredError

            raise MigrationRequiredError(
                f"Bench migration required: {bench_name} (v{bench_version} → v{fm_version})",
                suggestions=[f"Run 'fmx migrate {bench_name}'"],
            )

        output.warning(f"Bench migration required: {bench_name} (v{bench_version} → v{fm_version})\n", emoji_code="")
        blocks.hint(output, f"fmx migrate {bench_name}")
        # Exit 1, not 0: this refuses the command without doing anything, so `fm start x && ...`
        # and any CI step or systemd unit checking $? must see a failure.
        raise typer.Exit(1)


def _prompt_and_run_migration(
    output: OutputHandler,
    fm_config_manager: FMConfigManager,
    *,
    warning: str,
    detail: str,
    detail_emoji: str,
    prompt: str,
    choices: list[dict[str, str]],
    required_flag: str,
    start_notice: str,
    start_emoji: str,
    executor_kwargs: dict[str, Any],
    failure_error: str,
    failure_command: str,
    record_version: Callable[[], None] | None,
    success_notice: str,
    skip_error: str,
    skip_command: str,
    skip_warning: str | None = None,
    skip_note: str | None = None,
) -> None:
    """
    Warn about a pending migration, ask the user, then either run it or refuse the command.

    Serves both migration gates in ``app_callback``: the fm infrastructure gate and the bench
    gate (which runs either nested after a successful infrastructure update, or standalone when
    the infrastructure is already current).

    The order of side effects is part of the contract: warn -> detail -> prompt_ask -> (on
    "update") start notice -> build ``MigrationExecutor`` -> ``execute()`` *inside*
    ``temporary_stop(output)`` -> record the new version *only* after a successful execute ->
    success notice. A falsy execute result, or any answer other than "update", refuses the
    command with ``typer.Exit(1)``.

    Every parameter exists because the call sites genuinely differ; do not re-inline this:
    the wording and emoji placement (infra puts its emoji in the message and indents the
    detail line, bench passes the emoji separately), the executor arguments
    (``migrate_global_services`` vs ``target_benches``), where the new version is recorded
    (the infra gate passes ``record_version=None`` because the executor itself is the sole
    stamper of the services-tier ledger, while the bench gate still stamps via
    ``set_bench_migration_version(bench_path, ...)`` -- hence the callback), and the refusal
    text: the bench gate emits an extra "skipped"/"may not work" notice (``skip_warning`` /
    ``skip_note``) that the infrastructure gate does not.
    """
    output.warning(warning)
    output.print(detail, emoji_code=detail_emoji)
    output.print("", emoji_code="")

    try:
        choice = output.prompt_ask(
            prompt=prompt,
            choices=choices,
            default="update",
            required_flag=required_flag,
        )
    except NonInteractiveError:
        # The generic prompt_ask error echoes the PROMPT QUESTION as the failure reason; this
        # gate states the actual refusal and the one flag that unblocks it non-interactively
        # (`--yes` is the only confirmation bypass; see the CLI flag vocabulary).
        command = required_flag.split("'")[1]
        output.display_error(skip_error)
        output.print("No terminal to confirm", emoji_code="")
        blocks.hint(output, f"{command} --yes", because="proceeds without a prompt")
        raise typer.Exit(1) from None

    if choice == "update":
        output.print(start_notice, emoji_code=start_emoji)

        migrations = MigrationExecutor(
            fm_config_manager,
            **executor_kwargs,
            output_handler=output,
        )

        with temporary_stop(output):
            migration_status = migrations.execute()

        if not migration_status:
            output.display_error(failure_error)
            blocks.hint(output, failure_command)
            raise typer.Exit(1)

        if record_version is not None:
            record_version()
        output.effect(success_notice, emoji_code="✅ ")
        return

    if skip_warning is not None:
        output.print("", emoji_code="")
        output.warning(skip_warning)

    if skip_note is not None:
        output.print(skip_note, emoji_code="")
        output.print("", emoji_code="")

    output.display_error(skip_error)
    blocks.hint(output, skip_command)
    raise typer.Exit(1)


# An agent reading `--help` has no way to learn that the catalogue or the skill file exist, so
# the one place it is already looking says so. Herdr's CLI does the same, and the scoping line
# matters as much as the commands: without it an agent installs the skill for any passing mention.
#
# Two forms, because the audience arrives in two places. An agent given a task already knows the
# verb, so it opens `fmx create --help` and never the root page -- the one page that would have
# told it. The short form goes on every command; the full block, scoping sentence included, stays
# on the root, where someone is orienting rather than executing. Four lines repeated on 62 pages
# would be wallpaper, and wallpaper teaches a reader to skip the region everywhere.
_AGENT_EPILOG = (
    "[bold]Are you an AI agent?[/bold]\n"
    "  [cyan]fmx --help --json[/cyan]  the whole CLI as data: commands, flags, address shapes.\n"
    "  [cyan]fmx self skill[/cyan]     prints a skill file to install into your harness.\n"
    "Reach for them when a task involves a Frappe bench, not because one could be involved."
)

_AGENT_EPILOG_SHORT = (
    "Agent? [cyan]fmx --help --json[/cyan] is the whole CLI as data; "
    "[cyan]fmx self skill[/cyan] prints a skill file to install."
)

app = typer.Typer(no_args_is_help=True, rich_markup_mode="rich", cls=FMGroup, epilog=_AGENT_EPILOG)
# `command_prompt=""`: the default `$ ` is a prompt nobody types, and a copy takes it along.
# An example has three parts and they have to be told apart at a glance: `▸` marks where one
# starts, the command is indented under its own caption, and weight does the rest -- caption
# plain, command bold, detail dim. `syntax_highlight=False` because bash highlighting styles
# per token and overrides `command_style`.
#
# The prefix and the indent are Rich padding, never characters in the command string, so
# selecting the command line still yields exactly the command (typer-examples guards that with
# a test). `configure` alone is enough since 1.3.0: a bare `install(sub_app)` in each sub-app
# module no longer registers a competing default, and the global is read at render time.
_examples = ExamplesConfig(
    command_prompt="",
    command_style="bold",
    heading_style="",
    heading_prefix="▸ ",
    command_indent=3,
    syntax_highlight=False,
    # Filled from the address already on the command line, so `fmx shell lc1/shop.localhost
    # --help` prints examples that run as shown instead of examples naming `mybench`. Lazily
    # evaluated per render (`_providers.resolve_vars`), and beaten by a per-example `benchname=`
    # kwarg, which is why the commands no longer pass one.
    vars={"benchname": example_benchname, "sitename": example_sitename},
)
configure(_examples)
install(app, config=_examples)

# Rich help panels for `fm --help`, grouped by the shape of the address the command takes (see
# `frappe_manager/commands/arguments.py` for the underlying `Annotated` aliases). Every top-level
# command and sub-app below carries one of these explicitly: `rich_utils.py` puts any command left
# without a panel into an unlabelled "Commands" box that renders BEFORE all named panels, so a
# single omission would silently jump that command above this grouping. Panel order follows first
# appearance while registering commands (`typer/core.py` keeps declaration order, not alphabetical),
# so this order matches the order the `app.command(...)` block below registers them in.
_PANEL_BENCH = "BENCH address commands"
_PANEL_SITE = "BENCH/SITE address commands"
_PANEL_DOMAIN = "BENCH/DOMAIN address commands"
_PANEL_GLOBAL = "GLOBAL address commands"

# `apps`, `domain`, `tools` and `monitor` commands call `check_bench_migration_required`
# (defined above) at their own module's import time, so these must be imported after that
# function exists in this module's namespace -- unlike `self`/`services`/`ssl` above, which do
# not call it.
from frappe_manager.commands.apps import apps_app
from frappe_manager.commands.auth import auth_app
from frappe_manager.commands.domain import domain_app
from frappe_manager.commands.jobs import jobs_app
from frappe_manager.commands.maintenance import maintenance_app
from frappe_manager.commands.telemetry import telemetry_app
from frappe_manager.commands.tools import tools_app

app.add_typer(
    services_app,
    name="services",
    help="Manage the shared database servers and nginx proxy every bench uses",
    rich_help_panel=_PANEL_GLOBAL,
)
app.add_typer(
    self_app,
    name="self",
    help="Manage the fmx installation itself: upgrade it, pull images, stop everything, print its agent skill, uninstall",
    rich_help_panel=_PANEL_GLOBAL,
)
app.add_typer(
    ssl_app,
    name="ssl",
    help="Issue, import, renew, list and remove certificates, and manage DNS credentials and the dev CA",
    rich_help_panel=_PANEL_DOMAIN,
)
app.add_typer(apps_app, name="apps", help="Manage the apps installed on a bench", rich_help_panel=_PANEL_SITE)
app.add_typer(domain_app, name="domain", help="Manage a bench's alias domains", rich_help_panel=_PANEL_DOMAIN)
app.add_typer(tools_app, name="tools", help="Manage a bench's admin tools", rich_help_panel=_PANEL_SITE)
app.add_typer(
    auth_app,
    name="auth",
    help="Put an HTTP basic auth prompt in front of a bench: the site, the admin tools, or both",
    rich_help_panel=_PANEL_SITE,
)
app.add_typer(
    maintenance_app,
    name="maintenance",
    help="Put a bench's domains, aliases included, behind a maintenance page",
    rich_help_panel=_PANEL_SITE,
)
app.add_typer(
    jobs_app,
    name="jobs",
    help="Pause and resume a bench's background job processing (RQ workers)",
    rich_help_panel=_PANEL_SITE,
)
app.add_typer(
    telemetry_app,
    name="telemetry",
    help="Manage a bench's telemetry (APM) backends",
    rich_help_panel=_PANEL_SITE,
)



@app.callback()
def app_callback(
    ctx: typer.Context,
    verbose: Annotated[
        int,
        typer.Option(
            "--verbose",
            "-v",
            count=True,
            metavar="",
            show_default=False,
            help="Show more: -v what fmx changed and ran, -vv why it chose it.",
        ),
    ] = 0,
    log_level: Annotated[
        Literal["debug", "info", "warning", "error"] | None,
        typer.Option(
            "--log-level",
            metavar="LEVEL",
            help="Set log level explicitly: debug, info, warning or error.",
            case_sensitive=False,
        ),
    ] = None,
    no_color: Annotated[
        bool,
        typer.Option("--no-color", help="Render without colour. NO_COLOR in the environment does the same."),
    ] = False,
    progress: Annotated[
        ProgressMode,
        typer.Option(
            "--progress",
            help="How progress is drawn: 'auto' animates when you are at a terminal and no CI is detected, 'plain' prints one line per step and redraws nothing, 'none' prints no progress at all. --non-interactive and --events json both imply 'plain'.",
        ),
    ] = ProgressMode.auto,
    non_interactive: Annotated[
        bool,
        typer.Option(
            "--non-interactive",
            "-n",
            help="Run without interactive prompts. All prompts will error with suggestions for required flags.",
        ),
    ] = False,
    events: Annotated[
        EventStreamFormat | None,
        typer.Option(
            "--events",
            help="Stream what fmx does as it happens, machine-readably: one JSON line per event (JSONL), sealed with a terminal exit event. This is the EVENT stream, not a command's result -- for a result, use a command's own --json. Implies --non-interactive.",
        ),
    ] = None,
    version: Annotated[
        bool | None,
        typer.Option("--version", "-V", help="Show Version.", callback=version_callback),
    ] = None,
):
    """
    Docker Compose based CLI for managing Frappe benches.

    Create, manage, and develop isolated Frappe environments using containers. Each bench runs independently with its own apps, database, and configuration.
    """
    ctx.obj = {}

    # Every log record this invocation emits -- from any module, thread (via ctx_submit), or the
    # output mirror -- carries these ids.
    set_context(correlation_id=str(uuid.uuid4()), operation=ctx.invoked_subcommand)

    from frappe_manager.output_manager import get_global_output_handler, set_global_output_handler

    if log_level:
        level_name = log_level.upper()
    elif verbose >= 2:
        level_name = "DEBUG"
    elif verbose == 1:
        level_name = "INFO"
    else:
        level_name = "WARNING"

    ctx.obj["log_level"] = level_name
    # Counted from the level, not from the flag alone, so `--log-level debug` and `-vv` arrive at
    # the renderer as the same thing.
    ctx.obj["verbosity"] = {"DEBUG": 2, "INFO": 1}.get(level_name, 0)
    ctx.obj["verbose"] = ctx.obj["verbosity"] > 0
    # The flag names the STREAM, not a format for results: `--events json` replaces fm's rich
    # rendering with one JSON line per event. A command's own `--json` is the other thing, a
    # result document, and the two are deliberately not the same flag (compose does the same
    # split with `--progress json` and `ps --format json`).
    stream_events = events is not None
    # A command's own `--json` implies non-interactive too. It was harmless while every `--json`
    # command was a reader, because readers do not prompt; now that verbs answer, the first one
    # to reach a prompt with a pipe on stdout would ask a question nobody can see and wait for an
    # answer that never comes. Read from argv rather than a parameter: the flag belongs to the
    # child command, and this callback runs before it is parsed.
    from frappe_manager.main import _argv_asks_for_json

    wants_result = _argv_asks_for_json()
    ctx.obj["non_interactive"] = non_interactive or stream_events or wants_result
    ctx.obj["json"] = stream_events

    # The mode decides which sinks ATTACH, not which handler replaces which. `--events json`
    # detaches the terminal and attaches the event stream; the file sink is always there. Before
    # this, a machine-readable run meant the renderer was swapped out wholesale, which is why the
    # stream could only ever carry a transcript of the display API.
    # `getattr`, not `isinstance`: the class is a seam tests replace, and an isinstance against a
    # replaced name raises rather than answering.
    existing = get_global_output_handler()
    terminal = getattr(existing, "terminal", existing)
    # FileSink is attached here even though the help path never writes: it holds a lazy logger, so
    # the log file and the fm home appear on the first record rather than on construction. The old
    # wrapper opened the file as it was built, which made `fm start --help` create ~/frappe.
    sinks: list = [FileSink()]
    if stream_events:
        events_sink = EventSink(sys.stdout)  # noqa: TID251
        # First line of the run, before anything else can speak: it carries the schema version a
        # reader needs in order to read everything after it.
        events_sink.start_run(redact_argv(sys.argv[1:]))
        sinks.append(events_sink)
    basic_handler = SinkOutputHandler(terminal=None if stream_events else terminal, sinks=sinks)
    set_global_output_handler(basic_handler)
    # The handler exists before the command line is parsed, so this is the only moment the level
    # can reach it. Without this assignment `-v` changes the log file and nothing on screen.
    basic_handler.set_verbosity(ctx.obj["verbosity"])
    # One rule for three controls: anything that says "nobody is watching" wins over `auto`, and
    # an explicit mode wins over everything. `--non-interactive` and `--events json` already
    # meant plain before this flag existed, so neither changes behaviour by being named here.
    effective_progress = progress
    if progress is ProgressMode.auto and (non_interactive or stream_events or wants_result):
        effective_progress = ProgressMode.plain
    ctx.obj["progress"] = effective_progress.value
    basic_handler.set_progress_mode(effective_progress.value)
    # Read from argv, not from a command's parameter: the callback runs BEFORE any command body,
    # and the gates it runs can fail first. A `--json` run that died in the migration gate got
    # prose, because the only thing that knew JSON was wanted had not executed yet.
    #
    # Stop at `--`, and skip the passthrough commands: `fm shell` and `fm compose` forward their
    # tail to another program, so a `--json` meant for bench or docker is not a request to fm.
    if asked_for_json_result(ctx):
        basic_handler.set_json_results()
    output = basic_handler
    output.set_interactive_mode(non_interactive_flag=non_interactive or stream_events or wants_result)

    help_called = will_print_help(ctx)
    ctx.obj["is_help_called"] = help_called

    # `self skill` prints a static text file and reads nothing about this host, so it must not
    # CREATE one: the block below mints ~/frappe, writes fm_config.toml and starts the shared
    # stack. Treated like a help page, which is what it is -- documentation on stdout.
    prints_only = command_path(ctx) == "self skill"

    if not help_called and not prints_only:
        # Read BEFORE the line below, which creates CLI_DIR as a side effect of opening its log
        # file. Asking afterwards always answered "it already existed", which quietly disabled the
        # first-install cleanup: a host whose very first `fm` command failed to pull its images was
        # left with a half-made ~/frappe that then read as an existing install.
        created_home = not CLI_DIR.exists()

        # Read here, not at the prefetch below, because several things between the two CREATE this
        # file: `fm list` builds a ServicesManager, which writes it. Asking afterwards made an
        # observer command on a fresh host look like an existing install to every command after it.
        config_is_new = not CLI_FM_CONFIG_PATH.exists()

        output = get_global_output_handler()

        # "Working" names nothing, and this block owns the seconds before a command's own first
        # head appears: the docker probe, the services container checks and the migration gate all
        # run under it, so an operator watching a slow host was told only that something was happening.
        with spinner(output, "Checking fmx's own setup"):
            if not CLI_DIR.is_dir():
                if CLI_DIR.exists():
                    output.display_error(f"{CLI_DIR} exists but is not a directory! Aborting!")
                    raise typer.Exit(1)
                output.info(f"fmx directory doesn't exists! Created at -> {CLI_DIR!s}")
            CLI_DIR.mkdir(parents=True, exist_ok=True)
            CLI_BENCHES_DIRECTORY.mkdir(parents=True, exist_ok=True)

            global logger
            # Never attached. `-v` raises the RENDERER's level; it does not put the log file on
            # screen. With a console handler here every message arrived twice -- once rendered by
            # the handler, once again as a log record of that same rendering -- and results came
            # back wrapped in an [OUTPUT] DATA block that nothing could parse.
            console_level = None

            try:
                fm_config_manager: FMConfigManager = FMConfigManager.import_from_toml()
            except Exception as e:
                # A config fm cannot parse must not trap the commands that exist to clean up after
                # it. Every other command needs the config to do its job and still fails loudly.
                if not tolerates_broken_host(ctx):
                    raise
                output.warning(f"fm_config.toml could not be read ({e}); continuing with defaults.")
                fm_config_manager = FMConfigManager.defaults()
            file_level = fm_config_manager.logs.file_level

            # Theme (colors) + style (layout) from config; env FMX_THEME/FMX_STYLE win.
            from frappe_manager.output_manager.style import set_output_style
            from frappe_manager.output_manager.theme import apply_output_theme

            try:
                # The flag outranks the configured theme: it is this run's answer, and `mono`
                # already exists as the colourless one. NO_COLOR is honoured by rich itself.
                apply_output_theme(
                    "mono" if no_color else fm_config_manager.output.theme, fm_config_manager.output.colors
                )
                set_output_style(fm_config_manager.output.style)
            except Exception as e:  # cosmetic subsystem: warn + defaults, never block commands
                output.warning(f"Output theme/style config: {e} -- using defaults.")

            logger = log.get_logger(console_level=console_level, file_level=file_level)

            logger.info(f"{':' * 20}FM Invoked{':' * 20}")

            logger.info(f"RUNNING COMMAND: {redact_argv(sys.argv[1:])}")
            logger.info(f"LOG LEVEL: {level_name}")

            # Two commands must survive a host whose docker is already gone, because that host is
            # exactly where fm's leftovers would otherwise be permanent: `ssl ca` only ever touches
            # host trust stores, and `self uninstall` reports the docker half as un-removable and
            # still deletes the files and the CA.
            output.change_head("Checking the docker daemon")
            if not tolerates_broken_host(ctx) and not DockerClient().server_running():
                # An unreachable socket is not always a dead daemon: to a user outside the
                # docker group it answers exactly the same (B251). The group check prints
                # the group fix itself; only a user who could reach the socket is told to
                # start the service.
                if is_current_user_in_group("docker"):
                    raise DockerUnreachableError(
                        "Docker daemon not running. Please start docker service",
                        suggestions=[
                            "Start Docker Desktop, or 'sudo systemctl start docker' on Linux",
                            "Check which socket fmx is reaching with 'docker context ls'",
                        ],
                    )
                raise typer.Exit(1)

            invoked_command = ctx.invoked_subcommand or "no-command"

            # The first-install prefetch warms the whole stock stack (frappe, nginx, two
            # redis, mariadb, nginx-proxy, mailpit, adminer) so a first `fm create` does not
            # stall halfway. Commands that never touch those containers are exempt: `fm bake`
            # builds an image and pulls the one base image it is told to build FROM, so
            # prefetching the stack is pure waste, and on a CI runner it is waste that gets
            # paid on every job. The teardown commands are exempt for a sharper reason: after a
            # successful uninstall there is no fm_config.toml, so running one again would read as
            # a first install and PULL the entire stack on the way to removing it. Observers are
            # exempt because they answer a question about state that does not exist yet: `fm list`
            # on a fresh host has nothing to list and must not spend minutes pulling images first.
            #
            # `--dry-run` is exempt for the same reason, on the commands that make the promise:
            # a dry run must change nothing, and a prefetch pull is a change. Read from argv, not
            # from the command's own parameter -- this callback runs before Click has parsed the
            # subcommand's flags, so there is nothing else to read it from yet.
            dry_run_skips_services = asked_for_dry_run(ctx) and command_path(ctx) in DRY_RUN_PLAN_COMMANDS
            needs_stock_images = (
                not tolerates_broken_host(ctx)
                and command_path(ctx) not in OBSERVE_ONLY_COMMANDS
                and command_path(ctx) not in PRE_INSTALL_COMMANDS
                and invoked_command not in STOCK_IMAGE_PREFETCH_SKIP_COMMANDS
                and not dry_run_skips_services
            )
            # Asked of docker, not inferred from `config_is_new`. The config is a PROXY for "this
            # host has never been set up", and an observer breaks the proxy: `fm list` is exempt
            # from prefetching but still builds a ServicesManager, which writes fm_config.toml. So
            # on a fresh host `fm list` then `fm create` left the config looking established while
            # not one image had been pulled, and create died on "Required docker images not
            # available" -- the exact stall the prefetch exists to prevent, reachable by running
            # the most innocuous command first.
            if needs_stock_images:
                missing_images = missing_stock_images()
                if missing_images:
                    output.debug("Some images this needs are not on the machine yet. Pulling them...️", "🔍")

                    if not pull_docker_images(images=missing_images):
                        # Only the home THIS run created is cleaned up. Wiping CLI_DIR unconditionally
                        # deleted an existing install's logs and backups because one image pull failed.
                        if created_home and CLI_DIR.exists():
                            shutil.rmtree(CLI_DIR)
                        output.display_error("Aborting: could not pull every image fmx needs. Fix the cause named above, "
                            "then run the same command again.")
                        raise typer.Exit(1)

            # Bring the config file into existence before anything else can, so that the gates
            # below read a stamped ledger rather than an absent one. The version itself is written
            # by `export_to_toml`, which stamps any file it CREATES -- see `_baseline_a_new_host`.
            #
            # It has to happen here because a command may never save a setting at all (`fm info` on
            # a missing bench writes nothing), and it has to happen AFTER the prefetch because an
            # install that could not pull its images must not be recorded as a complete one.
            #
            # Skipped under `--dry-run` on a never-installed host: `export_to_toml` persists every
            # default (`[validation]`, `[logs]`, `[prune]`, ...) fm_config.toml does not have yet --
            # measured live, minting the file is exactly the mutation `--dry-run` promises not to
            # make. `fm_config_manager` stays usable from here on regardless: the gates below read
            # it as an in-memory object, never the file.
            if config_is_new and not dry_run_skips_services:
                fm_config_manager.export_to_toml()

            from frappe_manager.migration_manager.migration_constants import (
                MIGRATION_CHECK_WHITELIST_BENCH_COMMANDS,
                MIGRATION_CHECK_WHITELIST_COMMANDS,
            )

            # The command click resolved, as a full path ("start", "ssl add", "ssl ca status"),
            # recorded by the root group before this callback ran. Every whitelist below is keyed
            # by it.
            full_command = command_path(ctx) or invoked_command

            commands_skip_migration_check = MIGRATION_CHECK_WHITELIST_COMMANDS

            commands_skip_bench_migration = ["stop", "delete"] + MIGRATION_CHECK_WHITELIST_BENCH_COMMANDS

            # The group context never carries the subcommand's benchname, so the command's own
            # arguments are what resolve it here.
            bench_arg = get_bench_arg_from_context(ctx) or get_bench_arg_from_args(command_args(ctx))
            bench_path = CLI_BENCHES_DIRECTORY / bench_arg if bench_arg else None

            global_services_version = fm_config_manager.get_system_migration_version()
            current_version = Version(get_current_fm_version())
            infra_needs_migration = global_services_version < current_version

            bench_needs_migration_flag = False
            bench_version = None
            # A DIRECTORY is not a bench. Without its config the version probe reads 0.0.0, and
            # the gate offered to migrate something that was never created -- the half-built shape
            # a failed `fm create` leaves. Skipping here lets the command's own loader raise
            # `BenchConfigNotFoundError`, which names the bench, the missing file and the way out.
            bench_has_config = bool(bench_path and (bench_path / CLI_BENCH_CONFIG_FILE_NAME).exists())
            if bench_has_config and invoked_command not in commands_skip_bench_migration:
                bench_needs_migration_flag = bench_needs_migration(bench_path, current_version)
                if bench_needs_migration_flag:
                    bench_version = get_bench_migration_version(bench_path)

            should_check_migration = (
                # A teardown never has to migrate the state it is about to delete.
                not tolerates_broken_host(ctx)
                and invoked_command not in commands_skip_migration_check
                and full_command not in commands_skip_migration_check
                # A dry run never prompts (CLI flag vocabulary). Narrower than whitelisting
                # `update` outright: that would also exempt a REAL `fmx update` from the gate,
                # which must still refuse an unmigrated host. See migration_constants.py.
                and not dry_run_skips_services
            )

            if should_check_migration:
                output = get_global_output_handler()

                # Scenario 1: Infra needs migration. The gate either updates cleanly and falls
                # through, or raises typer.Exit(1), so the bench gate below runs only after a
                # successful infra update.
                if infra_needs_migration:

                    _prompt_and_run_migration(
                        output,
                        fm_config_manager,
                        warning=f"fmx's global services & configuration need migration: v{global_services_version} -> v{current_version}",
                        detail="This updates the shared services (mariadb, nginx-proxy) and fmx's own config",
                        detail_emoji="  ",
                        prompt="How would you like to proceed?",
                        choices=[
                            {"name": "Update now (recommended)", "value": "update"},
                            {"name": "Update later (run 'fmx services migrate' when ready)", "value": "skip"},
                        ],
                        required_flag="'fmx services migrate' (run migration explicitly)",
                        start_notice="\n🔄 Updating fmx's global services & configuration...\n",
                        start_emoji="",
                        executor_kwargs={
                            "migrate_global_services": True,
                            "auto_proceed": True,
                            "on_failure": "rollback",
                        },
                        failure_error="Global services & configuration update failed",
                        failure_command="fmx services migrate",
                        record_version=None,
                        success_notice=f"Global services & configuration updated to v{current_version}\n",
                        skip_error="Cannot proceed - fmx's global services & configuration need migration",
                        skip_command="fmx services migrate",
                    )

                # Scenario 2: Bench needs migration -- nested after the infra update above, or
                # standalone when the infra was already up-to-date.
                if bench_needs_migration_flag and bench_arg and bench_version:

                    def record_bench_version() -> None:
                        set_bench_migration_version(bench_path, current_version)  # type: ignore[arg-type]

                    _prompt_and_run_migration(
                        output,
                        fm_config_manager,
                        warning=f"Bench '{bench_arg}' needs migration: v{bench_version} -> v{current_version}",
                        detail="This may modify bench configuration and services.",
                        detail_emoji="",
                        prompt=f"Migrate bench '{bench_arg}' now?",
                        choices=[
                            {"name": "Update now", "value": "update"},
                            {"name": f"Update later (run 'fmx migrate {bench_arg}' when ready)", "value": "skip"},
                        ],
                        required_flag=f"'fmx migrate {bench_arg}' (run migration explicitly)",
                        start_notice=f"\nMigrating bench '{bench_arg}'...\n",
                        start_emoji="🔄 ",
                        executor_kwargs={
                            "target_benches": [bench_arg],
                            "auto_proceed": True,
                            "on_failure": "rollback",
                        },
                        failure_error=f"Bench migration failed for '{bench_arg}'",
                        failure_command=f"fmx migrate {bench_arg}",
                        record_version=record_bench_version,
                        success_notice=f"Bench '{bench_arg}' migrated to v{current_version}\n",
                        skip_warning=f"Skipped bench migration. Run 'fmx migrate {bench_arg}' when ready.",
                        skip_note="Note: Bench may not work correctly until migrated.",
                        skip_error=f"Cannot {invoked_command} '{bench_arg}' - migration required",
                        skip_command=f"fmx migrate {bench_arg}",
                    )

            # Every state-touching command holds the host lock SHARED for its lifetime: the
            # grip means "don't migrate under me". Shared grips never contend with each
            # other, so daily life is unchanged; a running migration (which holds it
            # EXCLUSIVE in MigrationExecutor.execute) makes this refuse instead. Taken AFTER
            # the gate and skipped for the migration commands, because a process conflicts
            # with its own grips: the gate's inline migration takes the exclusive grip and
            # releases it before this line runs. Pure observers hold NOTHING -- they must
            # keep working mid-migration (see OBSERVE_ONLY_COMMANDS, which also keeps them
            # from auto-starting the stack they are merely looking at).
            if full_command not in MIGRATION_COMMANDS and full_command not in OBSERVE_ONLY_COMMANDS:
                from frappe_manager.utils import process_lock

                host_lock = process_lock.acquire(
                    process_lock.migration_lock_path(), exclusive=False, holder=full_command
                )
                if host_lock is None:
                    output.display_error(
                        process_lock.busy_reason(
                            process_lock.migration_lock_path(),
                            default="a migration",
                            alive_suffix="is in progress on this host; wait for it to finish and retry.",
                        )
                    )
                    raise typer.Exit(1)
                # Referenced for the command's whole lifetime; the grip dies with the process.
                ctx.obj["host_lock"] = host_lock

            # The FULL command path ("services migrate", not just the group name): the
            # services manager gates its pre-rename escape hatch and its auto-start
            # behavior on which command is running, and the group name alone cannot tell
            # `fm services migrate` (must run against an old install) from
            # `fm services start` (must not).
            services_manager: ServicesManager = ServicesManager(
                verbose=ctx.obj["verbose"],
                invoked_subcommand=full_command,
            )

            output.change_head("Checking fmx's shared services")
            services_manager.init()

            # The global stack (mariadb, nginx-proxy) is a bench RUNTIME
            # dependency: a bench's schema lives in mariadb and the proxy is its only
            # route in, so a command that acts on a running bench needs both up. `bake`
            # touches neither -- it never loads a Bench, a database manager or the proxy,
            # it only builds an image -- so it needs the stack neither started NOR
            # created. That is what makes it usable on a throwaway runner: creation mints
            # DB passwords, allocates a subnet and pulls mariadb + nginx-proxy, all of
            # which a build discards. `migrate` owns its own service lifecycle, so the
            # stack is ensured for it but not started. `switch` is deliberately absent
            # from both lists: it runs bench migrate against mariadb.
            # `ssl ca` and `self uninstall` join `bake` here for a different reason: creating (let
            # alone starting) the shared stack on the way to tearing it down would resurrect the
            # very services being removed, and on a never-created host it would build them from
            # scratch just to delete them.
            if invoked_command != "bake" and full_command not in PRE_INSTALL_COMMANDS and not tolerates_broken_host(ctx):
                if dry_run_skips_services:
                    # `entrypoint_checks` both CREATES the shared stack on a never-installed host and
                    # STARTS it on a stopped one -- it has no `start=` value that asks it to do
                    # neither, which is the exact mutation `--dry-run` promises not to make. Skip the
                    # call outright; a command whose plan needs the mariadb manager gets it lazily
                    # from `_resolved_database_manager`, the same fallback `delete` already relies on.
                    if not services_manager.path.exists() or not services_manager.compose_path.exists():
                        note = (
                            "fmx's shared services (mariadb, postgres, nginx-proxy) aren't installed on "
                            "this host; a real run would create them first"
                        )
                        # A --json run answers the envelope even here: this exit used to print
                        # prose to stderr and NOTHING on stdout, which is exactly the shape the
                        # one-envelope contract forbids. Found by the pytest gate's first CI run.
                        if output.wants_structured_data:
                            output.print_data({"kind": "plan", "status": "not_installed", "note": note})
                        else:
                            output.print(note, emoji_code="")
                        raise typer.Exit(0)
                else:
                    try:
                        services_manager.entrypoint_checks(start=invoked_command != "migrate")
                    except ServicesNotCreated as e:
                        # Rolled back to nothing, so the next run is a first install again: the fix is
                        # to clear the cause and re-run, never to hunt for leftovers by hand. Same rule
                        # as the prefetch cleanup above -- only the home THIS run created goes, so a
                        # failure never deletes an existing install's logs and backups.
                        services_manager.remove_itself()
                        if created_home and CLI_DIR.exists():
                            shutil.rmtree(CLI_DIR)
                        output.display_error(f"{e}\nNothing was left behind. Fix the cause above, then run the command again.")
                        raise typer.Exit(1)

            ctx.obj["services"] = services_manager
            ctx.obj["fm_config_manager"] = fm_config_manager


from frappe_manager.commands.bake import bake
from frappe_manager.commands.code import code
from frappe_manager.commands.compose import compose
from frappe_manager.commands.create import create
from frappe_manager.commands.delete import delete
from frappe_manager.commands.deploy import switch
from frappe_manager.commands.info import info
from frappe_manager.commands.list import list as list_benches
from frappe_manager.commands.logs import logs
from frappe_manager.commands.migrate import migrate
from frappe_manager.commands.ngrok import ngrok
from frappe_manager.commands.prune import prune
from frappe_manager.commands.reset import reset
from frappe_manager.commands.restart import restart
from frappe_manager.commands.shell import shell
from frappe_manager.commands.start import start
from frappe_manager.commands.stop import stop
from frappe_manager.commands.update import update

# Grouped and ordered by rich_help_panel (see the constants above): every command carries an
# explicit panel, and their relative order here decides the panel order in `fm --help`.
app.command(name="start", rich_help_panel=_PANEL_BENCH)(start)
app.command(name="stop", rich_help_panel=_PANEL_BENCH)(stop)
app.command(name="code", rich_help_panel=_PANEL_BENCH)(code)
app.command(name="logs", rich_help_panel=_PANEL_BENCH)(logs)
app.command(
    name="compose",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel=_PANEL_BENCH,
)(compose)
app.command(name="info", rich_help_panel=_PANEL_BENCH)(info)
app.command(name="restart", rich_help_panel=_PANEL_BENCH)(restart)
app.command(name="migrate", rich_help_panel=_PANEL_BENCH)(migrate)
app.command(name="bake", cls=FMCommand, no_args_is_help=True, rich_help_panel=_PANEL_BENCH)(bake)
app.command(name="switch", cls=FMCommand, no_args_is_help=True, rich_help_panel=_PANEL_BENCH)(switch)
app.command(name="prune", cls=FMCommand, no_args_is_help=True, rich_help_panel=_PANEL_BENCH)(prune)
app.command(name="create", cls=FMCommand, no_args_is_help=True, rich_help_panel=_PANEL_SITE)(create)
# A teardown, not an ordinary bench command (the per-bench gate already exempts it via
# `commands_skip_bench_migration`): an operator must be able to delete a bench while fmx's
# global services sit mid-migration-limbo, the same way `self uninstall` tolerates a broken
# host. Without this, `fmx delete` refused with the services-migration prompt on any host a
# rolled-back `fmx services migrate` left behind -- measured live, it stranded a bench a
# migration drill had already rolled back, visible only as the harness's own cleanup failing.
app.command(name="delete", cls=BrokenHostCommand, rich_help_panel=_PANEL_SITE)(delete)
app.command(
    name="shell",
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
    rich_help_panel=_PANEL_SITE,
)(shell)
app.command(name="update", cls=FMCommand, no_args_is_help=True, rich_help_panel=_PANEL_SITE)(update)
app.command(name="reset", rich_help_panel=_PANEL_SITE)(reset)
app.command(name="ngrok", rich_help_panel=_PANEL_DOMAIN)(ngrok)
app.command(name="list", rich_help_panel=_PANEL_GLOBAL)(list_benches)


def _stamp_agent_epilog(typer_app: typer.Typer) -> None:
    """Give every command and group the short agent line, once, after registration.

    Done here rather than at each `app.command(...)` because a line that has to be remembered at
    62 call sites is a line that will be missing from the next one. Anything that already carries
    an epilog keeps it: the root's full block is set on the Typer instance itself.
    """
    for info in typer_app.registered_commands:
        if not info.epilog:
            info.epilog = _AGENT_EPILOG_SHORT
    for group in typer_app.registered_groups:
        if group.typer_instance is None:
            continue
        if not group.typer_instance.info.epilog:
            group.typer_instance.info.epilog = _AGENT_EPILOG_SHORT
        _stamp_agent_epilog(group.typer_instance)


_stamp_agent_epilog(app)


__all__ = [
    "app",
    "app_callback",
    "check_bench_migration_required",
    "get_bench_arg_from_args",
    "get_bench_arg_from_context",
]
