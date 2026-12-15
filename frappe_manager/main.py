import atexit
import os
import signal
import sys
from pathlib import Path

from frappe_manager import CLI_LOG_DIRECTORY
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.logger import get_logger, log
from frappe_manager.output_manager.globals import get_global_output_handler, set_global_output_handler
from frappe_manager.output_manager import blocks
from frappe_manager.output_manager.rich_output import RichOutputHandler

# frappe_manager.commands, utils.docker and utils.helpers are imported at their use sites BELOW
# the root check, not here: each calls get_logger() at module scope, opening logs/fm.log as an
# import side effect, so hoisting them to the top would run that before cli_entrypoint() gets to
# refuse root -- `sudo -E fm` would then leave a root-owned fm.log the next non-root fm run cannot
# write.


def _run_app(app) -> None:
    """Invoke the CLI, answering a USAGE error -- and an interrupt -- the same way whichever
    channel the caller asked for.

    A stray argument is rejected by click before any command body runs, so the per-command error
    path cannot see it: four of the twelve `--json` commands answered their most likely mistake
    with rich usage text on stdout and no JSON at all, and under `--events json` a missing
    argument put its whole help page into the JSONL stream (26 of 28 lines on `services restart`)
    while the stream itself never said what was wrong.

    Standalone mode is given up on the human path now too, not only the machine-readable one: it
    is what turns an `Abort` into a hardcoded exit 1, where an interrupt must exit 130 like any
    other, before this function ever sees it. A bare `KeyboardInterrupt` never reaches an
    `except` here either way -- typer's own standalone dispatch converts it to `Exit(130)` first,
    which the `code` check below already turns into `SystemExit(130)`. Only `Abort` -- today,
    only Ctrl-D mid-prompt raises one -- needed a handler. Click's own rendering for both an
    Abort and a usage error is reproduced below, so giving up standalone mode changes the EXIT
    CODE on the human path, nothing else a person sees.
    """
    # typer 0.27 vendored click: `main()` below raises typer's OWN exceptions, and catching
    # click's lets a `--json` usage error escape with empty stdout, which is the bug this guards.
    # Abort lives on typer itself, not in the vendored click package beside UsageError.
    from typer._click.exceptions import UsageError
    from typer.exceptions import Abort

    wants_json_result = _argv_asks_for_json()
    streams_events = _argv_streams_events()
    machine_readable = wants_json_result or streams_events

    _flatten_help_panels()

    if not machine_readable:
        # Standalone mode would otherwise render and exit on a usage error before any `except`
        # here could run, so the hint is attached to the message at RAISE time instead -- the
        # rendering below just reads back whatever `.format_message()` returns.
        _teach_misplaced_globals()
        try:
            # `app(standalone_mode=False)` is what `app()` already resolves to internally
            # (`Typer.__call__` -> `get_command(app)(...)` -> `BaseCommand.__call__` ->
            # `self.main(...)`) -- just without the automatic exit that mode normally does.
            code = app(standalone_mode=False)
            if code:
                raise SystemExit(code)
        except Abort:
            # An interrupt exits 130 everywhere, not just on `fmx ngrok`. Standalone mode's own
            # Abort handler hardcodes exit 1 -- the bug -- which is why it is given up above;
            # this reproduces what that handler would have rendered.
            _render_abort_like_standalone_would(app)
            raise SystemExit(130) from None
        except UsageError as e:
            _render_click_error_like_standalone_would(app, e)
            raise SystemExit(e.exit_code) from e
        return

    from typer.main import get_command

    if wants_json_result and _argv_asks_for_help():
        _emit_catalog(get_command(app))
        return

    # `--events json` owns stdout for one RUN, and a help page is not part of a run, so it keeps
    # rendering to stderr there. Under `--json` the catalogue above is the document instead.
    _render_help_on_stderr()

    try:
        # Click RETURNS a typer.Exit's code here rather than exiting, because standalone mode is
        # what normally turns it into SystemExit. Dropping this value made every `--json` command
        # that REFUSES -- the migration gate, a guard that exits 1 -- report success with empty
        # output, while the same command without `--json` printed its reason and exited 1.
        code = get_command(app).main(standalone_mode=False)
        if code:
            raise SystemExit(code)
    except Abort:
        # Same answer as the human branch above: 130, not 1. A `--json`/`--events` run must also
        # still finish with one parseable document, which this used to skip entirely, leaving
        # stdout empty with just an exit code.
        if streams_events:
            _emit_event_failure("Interrupted", [], "Interrupted")
        else:
            interrupted = Exception("Interrupted")
            interrupted.error_type = "Interrupted"
            _emit_json_error(interrupted, get_global_output_handler(), exit_code=130)
        raise SystemExit(130) from None
    except UsageError as e:
        from frappe_manager.exceptions import MissingArgumentError

        # `command_path` already starts with the name the program was invoked as, which is `fmx`
        # as often as `fm` now. Re-prefixing it produced "Run 'fm fmx list --help'".
        hint = f"Run '{e.ctx.command_path} --help'" if e.ctx else "Pass --help"
        # Measured on two agent trials: both lost a call to `fmx create NAME --non-interactive`,
        # because a global option is only global BEFORE the subcommand and click's refusal says
        # only that it does not exist.
        hints = [h for h in (_misplaced_global_option(e), hint) if h]
        # A command that declares `no_args_is_help` raises with the help PAGE as its message, and
        # that page is an empty string once rich has drawn it, so the event would carry no reason.
        message = e.format_message().strip() or "Missing arguments"
        # The class a caller branches on is click's, not the wrapper fm carries the message in:
        # every usage error went out as `MissingArgumentError`, so an unknown flag and a missing
        # argument were indistinguishable in the one field that is safe to branch on.
        kind = type(e).__name__
        if streams_events:
            handler = get_global_output_handler()
            if not _emit_event_failure(message, hints, kind):
                handler.display_error(message)
                for line in hints:
                    handler.print(f"  • {line}", emoji_code="")
        else:
            wrapped = MissingArgumentError(message, hints)
            wrapped.error_type = kind
            # A global flag's bad value is refused before the callback runs, so nothing has marked
            # this run as wanting JSON yet and the envelope is declined -- which left `fmx
            # --log-level banana list --json` printing NOTHING at all, exit 2 with no reason. The
            # human rendering is the floor: a refusal always says something.
            if not _emit_json_error(wrapped, get_global_output_handler(), exit_code=e.exit_code):
                _render_click_error_like_standalone_would(app, e)
        raise SystemExit(e.exit_code) from e


def _rich_markup_mode(app):
    """`get_command(app).rich_markup_mode`, or None if `app` cannot be resolved into one -- the
    human path (see `_run_app`) calls `app` directly rather than through `get_command`, and a
    test double standing in for it there must still fall back to the plain-text render rather
    than crash reporting an interrupt."""
    try:
        from typer.main import get_command

        return get_command(app).rich_markup_mode
    except Exception:
        return None


def _render_abort_like_standalone_would(app) -> None:
    """What standalone mode's own `Abort` handler renders -- reproduced because giving up
    standalone mode (see `_run_app`) also gives up that automatic rendering."""
    from typer.core import HAS_RICH

    if HAS_RICH and _rich_markup_mode(app) is not None:
        from typer import rich_utils

        rich_utils.rich_abort_error()
    else:
        from typer._click.utils import echo

        echo("Aborted!", file=sys.stderr)


def _render_click_error_like_standalone_would(app, error) -> None:
    """What standalone mode's own `ClickException` handler renders -- see
    `_render_abort_like_standalone_would`."""
    from typer.core import HAS_RICH

    if HAS_RICH and _rich_markup_mode(app) is not None:
        from typer import rich_utils

        rich_utils.rich_format_error(error)
    else:
        error.show()


def _misplaced_global_option(error) -> str | None:
    """The hint for `fmx CMD --global-flag`, or None when the flag is not a global one.

    Click resolves an option against the command it follows, so a global lands as "No such
    option" with nothing saying it exists one level up. The root is taken from the error's OWN
    context chain, never from a captured app: this runs inside an exception class shared with
    every other click program in the process, including a test's throwaway one.
    """
    name = getattr(error, "option_name", None)
    ctx = getattr(error, "ctx", None)
    if not name or ctx is None or ctx.parent is None:
        return None
    # Walked rather than read off `command_path`, which starts with argv[0] -- "python -m pytest"
    # as readily as "fmx".
    names = []
    while ctx.parent is not None:
        names.append(ctx.command.name)
        ctx = ctx.parent
    if name not in {opt for param in ctx.command.params for opt in param.opts}:
        return None
    tail = " ".join(reversed(names))
    return f"{name} is a global option and goes before the command: 'fmx {name} {tail} …'"


def _teach_misplaced_globals() -> None:
    """Make `NoSuchOption` say so when the option exists on the ROOT, not on this command.

    Patched onto the exception class rather than handled around `app()`: standalone mode renders
    and exits inside click, so nothing outside it ever sees the error.
    """
    from typer._click.exceptions import NoSuchOption

    original = NoSuchOption.format_message
    # Installing twice would stack the hint; the method's own module says whether it is ours.
    if original.__module__ == __name__:
        return

    def format_message(self) -> str:
        hint = _misplaced_global_option(self)
        return f"{original(self)}\n\n{hint}" if hint else original(self)

    NoSuchOption.format_message = format_message


def _argv_asks_for_json() -> bool:
    """`--json` before any `--`; after it the words belong to the child command."""
    argv = sys.argv[1:]
    if "--" in argv:
        argv = argv[: argv.index("--")]
    return "--json" in argv


def _argv_streams_events() -> bool:
    """`--events` before any `--`; after it the words belong to the child command."""
    argv = sys.argv[1:]
    if "--" in argv:
        argv = argv[: argv.index("--")]
    return "--events" in argv


def _argv_asks_for_help() -> bool:
    """`--help` or `-h` before any `--`; after it the words belong to the child command."""
    argv = sys.argv[1:]
    if "--" in argv:
        argv = argv[: argv.index("--")]
    return "--help" in argv or "-h" in argv


def _argv_command_path() -> list[str]:
    """The words that name a command: everything before the first option, and never a value."""
    path = []
    for token in sys.argv[1:]:
        if token.startswith("-"):
            break
        path.append(token)
    return path


def _emit_catalog(cli) -> None:
    """`--help --json`: what fmx can do, as the same envelope every result uses.

    The whole catalogue is ~97 KB, so an empty path answers with the index and a named command
    answers with that one entry; a caller never pays for commands it did not ask about.
    """
    import json

    from frappe_manager.catalog import catalog
    from frappe_manager.output_manager.envelope import json_envelope

    path = _argv_command_path()
    found = catalog(cli, path)
    if found is None:
        # Printed here rather than through `_emit_json_error`, which answers only once the
        # callback has upgraded the handler -- and the callback never runs for a help page.
        from frappe_manager.output_manager.envelope import json_error_envelope

        refusal = json_error_envelope(
            error=f"No such command: {' '.join(path)}",
            next_commands=["Run 'fmx --help --json' for every command"],
            error_type="NoSuchCommand",
            exit_code=2,
        )
        print(json.dumps(refusal, indent=2))  # noqa: T201 -- stdout is the caller's here
        raise SystemExit(2)
    print(json.dumps(json_envelope(found), indent=2, default=str))  # noqa: T201 -- stdout is the caller's here


def _render_help_on_stderr() -> None:
    """Point typer's help renderer at stderr for the rest of the run.

    Typer builds one console for every help page and it writes to stdout, which `--events json`
    owns: `fmx --events json list --help` put 29 unparseable lines into the stream, and every
    command declaring `no_args_is_help` put its whole page there. The page is still printed, so a
    person who asked for help still reads it -- just not on the channel a parser is reading.

    The `--help` option itself is the second writer: it echoes whatever `get_help()` returned,
    which is an empty string once rich has drawn the page elsewhere, and a bare newline on stdout
    is one more line a JSONL reader has to forgive.
    """
    from typer import rich_utils
    from typer._click import decorators

    build = rich_utils._get_rich_console  # noqa: SLF001 -- typer's own help path reads this global
    if getattr(build, "_fm_stderr", False):
        return

    def _stderr_console(stderr: bool = False):  # noqa: ARG001 -- signature typer calls it with
        return build(stderr=True)

    _stderr_console._fm_stderr = True  # noqa: SLF001 -- marks the swap so a second run is a no-op
    rich_utils._get_rich_console = _stderr_console  # noqa: SLF001 -- the global typer resolves at call time

    echo = decorators.echo

    def _stderr_echo(message=None, file=None, nl=True, err=False, color=None):  # noqa: ARG001 -- overridden below
        echo(message, file=file, nl=nl, err=True, color=color)

    decorators.echo = _stderr_echo


class _StyledPanel:
    """A help group drawn in whatever style `output_manager.style` resolved.

    `none` is a heading with the rows indented under it; `rail` puts the same `┃` down the left
    that a bench carries in `fmx info`; `box` keeps typer's own frame. The point is that one
    setting governs the help page and the cards, so the two cannot drift into looking like
    different products.

    The ERROR panel is never drawn through this -- there the frame is what makes a refusal look
    different from output as it scrolls past.
    """

    def __init__(self, renderable, title=None, **kwargs):
        self.renderable = renderable
        self.title = title
        self.kwargs = kwargs

    def __rich_console__(self, console, options):
        from rich.panel import Panel
        from rich.segment import Segment
        from rich.style import Style
        from rich.text import Text

        from frappe_manager.output_manager.style import get_output_style

        style = get_output_style()
        title = str(self.title or "")

        if style.card == "box":
            # typer passes its own title_align/border_style, so they are not re-specified here.
            self.kwargs.setdefault("title_align", "left")
            yield Panel(self.renderable, title=title, **self.kwargs)
            return

        yield Segment.line()
        yield from console.render(Text(title, style="bold"), options)

        glyph = style.rail_active if style.card == "rail" else ""
        # `render_lines` is what makes the rail survive wrapping: the mark is re-drawn on every
        # physical line rather than concatenated onto a string that rich then wraps where it likes.
        # "green" literally, not the `fm.rail.active` token: typer renders help through its own
        # console, which does not carry fmx's theme, and an unknown token raises mid-page.
        prefix = Segment(f"{glyph} " if glyph else "  ", Style.parse("green") if glyph else None)
        inner = options.update(width=options.max_width - 2)
        for line in console.render_lines(self.renderable, inner, pad=False):
            yield prefix
            yield from line
            yield Segment.line()


def _flatten_help_panels() -> None:
    """Draw help pages without panel frames, and nothing else without them.

    Scoped by WRAPPING typer's help renderer rather than by deciding from argv which runs are
    help: `no_args_is_help` prints the same page for a bare `fmx` or a bare group, with no
    `--help` to detect, and an argv rule missed exactly that. Everything typer draws inside
    `rich_format_help` is a help page by definition; refusals go through `rich_format_error`,
    which this never enters, so an error keeps the frame that makes it look like one.

    Both modules that draw help panels are swapped: typer's own renderer, and `typer_examples`,
    which owns the Examples block and imported `Panel` separately. The `$ ` prompt those
    examples used to carry is NOT stripped here: typer-examples 1.2.0 added `command_prompt`
    for it, and `commands/__init__.py` sets it through that supported API.
    """
    from typer import rich_utils
    from typer_examples import _renderer

    render = rich_utils.rich_format_help
    if getattr(render, "_fm_flat", False):
        return

    def _flat_format_help(*args, **kwargs):
        from frappe_manager.commands import _AGENT_EPILOG_SHORT

        obj = args[0] if args else kwargs.get("obj")
        # typer prints the epilog BEFORE typer-examples appends its Examples block, which puts
        # the agent line mid-page. Held back and printed last, so a page ends where it should.
        held = getattr(obj, "epilog", None) if getattr(obj, "epilog", None) == _AGENT_EPILOG_SHORT else None
        if held:
            obj.epilog = None

        typer_panel, examples_panel = rich_utils.Panel, _renderer.Panel
        rich_utils.Panel = _renderer.Panel = _StyledPanel
        try:
            result = render(*args, **kwargs)
        finally:
            rich_utils.Panel, _renderer.Panel = typer_panel, examples_panel
            if held:
                obj.epilog = held

        if held:
            from rich.text import Text

            console = rich_utils._get_rich_console()  # noqa: SLF001 -- the console typer just drew on
            console.print()
            console.print(Text.from_markup(held))

        return result

    _flat_format_help._fm_flat = True  # noqa: SLF001 -- marks the swap so a second run is a no-op
    rich_utils.rich_format_help = _flat_format_help


def _emit_event_failure(
    message: str,
    next_commands: list[str],
    kind: str,
    subject: str | None = None,
    path: str | None = None,
    details: dict | None = None,
) -> bool:
    """A failure as one `error` event carrying everything the `--json` envelope carries.

    False when the stream was never opened -- a bad ROOT option fails inside `make_context`,
    before the callback that attaches the sink has run -- so the caller renders it for a person.
    """
    emit = getattr(get_global_output_handler(), "emit_failure", None)
    if emit is None:
        return False
    emit(message, next_commands, kind, subject=subject, path=path, details=details)
    return True


def _emit_refusal_envelope(code: int) -> None:
    """A command that refuses with `display_error` plus a bare exit still answers a `--json` run.

    That path reaches neither the usage-error branch nor the exception handlers, so stdout was
    empty and the caller had an exit code and no reason -- measured on `fmx domain remove` with a
    bad address and on a `fmx restart` whose site check failed.
    """
    if code == 0:
        return
    try:
        import json

        handler = get_global_output_handler()
        # Same guard as `_emit_json_error`: under `--events json` stdout is the JSONL stream, and
        # the refusal already reached it as an `error` event through `display_error`'s sink.
        if _argv_streams_events() or not getattr(handler, "wants_structured_data", False):
            return
        if handler.result_emitted:
            return
        reason = handler.last_refusal
        if not reason:
            return

        from rich.text import Text

        from frappe_manager.output_manager.envelope import json_error_envelope

        envelope = json_error_envelope(
            error=Text.from_markup(reason.strip()).plain,
            error_type="CommandRefused",
            exit_code=code,
        )
        print(json.dumps(envelope, indent=2, default=str))  # noqa: T201 -- stdout is the caller's here
        handler.note_result_emitted()
    except Exception:
        # The envelope must never mask the refusal it describes.
        return


def cli_entrypoint():
    """
    Main CLI entry point.

    Initializes a basic RichOutputHandler early; app_callback (commands/__init__.py) replaces it
    with a SinkOutputHandler once the command line is parsed, attaching the file sink and, under
    `--events json`, the stream sink.
    """
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)

    basic_handler = RichOutputHandler()
    set_global_output_handler(basic_handler)

    # Apply output theme/style early (env/default) so even pre-config output is
    # themed; re-applied with fm_config values in app_callback.
    from frappe_manager.output_manager.style import set_output_style
    from frappe_manager.output_manager.theme import apply_output_theme

    try:
        apply_output_theme()
        set_output_style()
    except Exception as e:  # cosmetic subsystem: NEVER brick the CLI
        basic_handler.warning(f"Output theme/style: {e} -- using defaults.")
        os.environ.pop("FMX_THEME", None)
        os.environ.pop("FMX_STYLE", None)
        apply_output_theme()
        set_output_style()

    # Refuse root before app() runs, before app_callback creates CLI_DIR or any command touches
    # disk/docker: as root, Frappe's own bench exits 1 unless `frappe_user` is set (fm does not
    # set it, so web/workers land in FATAL behind a 502), the fixedly-named service containers
    # (fm_mariadb, fm_nginx-proxy) collide with a non-root fm on the same host, and anything
    # written before the refusal is root-owned inside ~/frappe, requiring sudo to remove.
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # display_error + SystemExit rather than handler.exit(os_exit=True): the latter routes
        # through builtins `exit`, which only exists while `site` is loaded, and this refusal has
        # to hold in every packaging of fm. Same :no_entry: styling either way.
        basic_handler.display_error(
            "fmx must not run as root. Run it as the user that owns the benches, "
            "and put that user in the 'docker' group if docker is unreachable."
        )
        raise SystemExit(1)

    # click runs the program with _{PROG}_COMPLETE set to collect tab completions (derived from
    # the invoked name, so "fm" sets _FM_COMPLETE and "fmx" sets _FMX_COMPLETE); a stray line
    # there corrupts them.
    # After the root refusal on purpose: `sudo fm` must refuse without nagging about a rename first.
    if (
        Path(sys.argv[0]).name == "fm"
        and "_FM_COMPLETE" not in os.environ
        and "_FMX_COMPLETE" not in os.environ
    ):
        basic_handler.warning("'fm' is deprecated; use 'fmx' instead.")

    # Deferred on purpose: see the import comment at the top of this module.
    from frappe_manager.commands import app

    # SIGTERM seals the stream the way SIGINT does. `--events json` promises a run "sealed with a
    # terminal exit event"; a consumer killed by an orchestrator otherwise reads a stream that
    # stops mid-event, indistinguishable from a crashed writer or a truncated pipe. 143 is the
    # shell's own code for it (128 + SIGTERM).
    def _seal_on_sigterm(_signum, _frame):
        _emit_json_exit(ok=False, code=143)
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, _seal_on_sigterm)

    try:
        _run_app(app)
        _emit_json_exit(ok=True, code=0)
    except SystemExit as e:
        # typer.Exit / click abort paths: SystemExit is not an Exception, so it
        # bypasses the handlers below; the --events stream still gets its terminal event.
        code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        _emit_refusal_envelope(code)
        _emit_json_exit(ok=code == 0, code=code)
        raise
    except FrappeManagerException as e:
        try:
            from frappe_manager.metadata_manager import FMConfigManager

            fm_config = FMConfigManager.import_from_toml()
            file_level = fm_config.logs.file_level
        except Exception:
            file_level = "DEBUG"

        try:
            log.get_logger(file_level=file_level)
        except Exception:
            # The failure being reported may BE the config this reads: a bad `[logs] file_level`
            # made the handler raise the same error again, so a one-line typo came out as a raw
            # traceback. The last handler standing renders, it never re-raises.
            log.get_logger(file_level="DEBUG")
        logger = get_logger(component="main")
        output = get_global_output_handler()

        # getattr for the same reason as `details` below: the last handler standing must not
        # itself raise on an exception whose __init__ never reached FrappeManagerException.
        code = getattr(e, "exit_code", 1)

        # JSON mode replaces the HUMAN rendering and nothing else: the file log and the teardown
        # below still run. Exiting here instead made a failed `--json` run the one failure fm
        # never recorded, which is the opposite of what the file is for.
        rendered_as_json = _emit_json_error(e, output, exit_code=code)

        # The stream carried only the reason, so the same failure was actionable as a `--json`
        # result and a dead end as an event -- which is the reader `--events json` exists for.
        suggestions = list(getattr(e, "suggestions", None) or [])
        # `_argv_streams_events`, not the presence of the method: a human run holds the same
        # handler, and emitting there would swallow the rendering a person is waiting for.
        streamed = _argv_streams_events() and _emit_event_failure(
            str(e).strip(),
            suggestions,
            type(e).__name__,
            subject=getattr(e, "subject", None),
            path=str(getattr(e, "path", "")) or None,
            details=_exception_details(e),
        )

        if not rendered_as_json and not streamed:
            # No "Error Occurred" prefix: the ⛔ glyph and the red style already say that, and the
            # words pushed the part that matters -- what went wrong -- further right on every error.
            output.display_error(str(e).strip())

            # getattr, not e.details: this is the last handler standing, and must not itself raise
            # on an exception whose __init__ never reached FrappeManagerException -- that would let
            # an AttributeError escape cli_entrypoint, giving the user a bare traceback instead of
            # the log line below.
            details = getattr(e, "details", None)
            if details:
                output.display_error(f"Details: {details}")

            # One render for every exception class, so a subclass only has to carry the strings.
            for suggestion in getattr(e, "suggestions", None) or []:
                output.print(f"  • {suggestion}", emoji_code="")

            blocks.fact(output, "More info about error is logged in", str(CLI_LOG_DIRECTORY / "fm.log"))

        output.stop()

        from frappe_manager.utils.helpers import capture_and_format_exception

        exception_traceback: str = capture_and_format_exception()
        logger.error(f"FM Exception: {e.__class__.__name__}: {e!s}\n{exception_traceback}")
        _emit_json_exit(ok=False, code=code)
        exit(code)

    except Exception as e:
        try:
            from frappe_manager.metadata_manager import FMConfigManager

            fm_config = FMConfigManager.import_from_toml()
            file_level = fm_config.logs.file_level
        except Exception:
            file_level = "DEBUG"

        log.get_logger(file_level=file_level)
        logger = get_logger(component="main")
        output = get_global_output_handler()

        # Same envelope the FrappeManagerException branch emits: a script parsing --json on the
        # failure path it most needs must not be handed empty stdout and English prose instead.
        rendered_as_json = _emit_json_error(e, output, exit_code=1)

        if not rendered_as_json:
            output.display_error(f"[fm.error]Unexpected Error[/fm.error] {str(e).strip()}")
            blocks.fact(output, "More info about error is logged in", str(CLI_LOG_DIRECTORY / "fm.log"))
        output.stop()

        from frappe_manager.utils.helpers import capture_and_format_exception

        exception_traceback: str = capture_and_format_exception()
        logger.error(f"Unexpected Exception:\n{exception_traceback}")
        # Whatever the envelope named, so a reader's `exit_code` and the shell's agree.
        code = getattr(e, "exit_code", 1)
        _emit_json_exit(ok=False, code=code)
        exit(code)

    finally:
        atexit.register(exit_cleanup)


def _emit_json_exit(ok: bool, code: int) -> None:
    """Close the ``fm --events json`` JSONL stream with an exit event; no-op in rich mode."""
    try:
        handler = get_global_output_handler()
        emit_exit = getattr(handler, "emit_exit", None)
        if emit_exit is not None:
            emit_exit(ok=ok, code=code)
    except Exception:
        # The terminal event is telemetry; it must never mask the run's own outcome.
        pass


def _exception_details(error: Exception) -> dict:
    """`.details` as a dict, or `{}`: `FrappeManagerException.__init__`'s second positional
    parameter is typed as one, but at least one caller passes a plain string there instead, and a
    non-dict must not reach `json_error_envelope`/`dict()`, which would raise on it."""
    details = getattr(error, "details", None)
    return details if isinstance(details, dict) else {}


def _emit_json_error(error: Exception, output, exit_code: int | None = None) -> bool:
    """Print the failure as the same envelope a success takes. False when nobody asked for one.

    `suggestions` already exist on fm's own exceptions, rendered as bullets for a human; they are
    the `next` field here, so a program is told what to run instead of having to read prose.

    A caller that knows the code passes it -- a usage error's is click's, not the wrapper's.
    Otherwise fm's own exceptions carry theirs, and anything else exits 1.
    """
    if exit_code is None:
        exit_code = getattr(error, "exit_code", 1)
    try:
        # The stream owns stdout when `--events json` is on, and a command's own `--json` now
        # answers there as a `result` event -- so a pretty envelope printed here would put a
        # ten-line document in the middle of a JSONL stream. The failure travels as an `error`
        # event instead; the caller that asked for events already gets the same facts.
        if _argv_streams_events() or not getattr(output, "wants_structured_data", False):
            return False

        import json

        from rich.text import Text

        from frappe_manager.output_manager.envelope import json_error_envelope

        envelope = json_error_envelope(
            # The message was written for a terminal and carries rich markup; a parser must not
            # be handed `[bold]` as part of the reason.
            error=Text.from_markup(str(error).strip()).plain,
            subject=getattr(error, "subject", None),
            path=str(getattr(error, "path", "")) or None,
            next_commands=list(getattr(error, "suggestions", None) or []),
            # A usage error sets this: the class that matters is click's, not the wrapper fm
            # carried its message in.
            error_type=getattr(error, "error_type", error.__class__.__name__),
            exit_code=exit_code,
            # `fmx switch`'s DeployError carries outcome/parked/image/stage here on a failure;
            # every other exception's `.details` is `{}` (FrappeManagerException's own default).
            details=_exception_details(error),
        )
        print(json.dumps(envelope, indent=2, default=str))  # noqa: T201 -- stdout is the caller's here
        return True
    except Exception:
        # The envelope must never mask the failure it describes.
        return False


def exit_cleanup():
    """
    This function is used to perform cleanup at the exit.
    """
    from frappe_manager.utils.docker import process_opened
    from frappe_manager.utils.helpers import remove_zombie_subprocess_process

    remove_zombie_subprocess_process(process_opened)
    output = get_global_output_handler()
    output.stop()
