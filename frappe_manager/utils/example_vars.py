"""Template values for `@example` code lines, filled from the address already typed.

`fmx shell lc1 --help` prints examples somebody is about to COPY, so every one of them that
still said `mybench` had to be edited by hand before it would run. These resolvers put the
typed bench -- and the site it serves -- into the lines instead.

The bench half and the site half are resolved SEPARATELY. typer-examples can auto-fill a
variable named after the positional parameter (`_providers.resolve_vars`), but that parameter
holds the whole `BENCH/SITE` address, so an example reading `{benchname}/shop.example.com`
would render `lc1/shop.localhost/shop.example.com` -- a line that copies into a failure. Two
variables keep each half in the slot it belongs to.

Nothing here validates: `--help` is answered before any argument callback runs, stays offline
and instant, and a name that does not exist is visible in the line the operator is reading.
The one disk touch is the typed bench's own `bench_config.toml`, read for its primary site and
silently skipped when absent or unreadable, the same tolerance `utils/callbacks._recorded_sites`
has for the same file.
"""

import sys

import typer

# What an example falls back to when no address was typed: the generated docs pages and a bare
# `fmx shell --help` both land here. `scripts/update_cli_docs.py:format_examples` carries the
# same two strings, because the generator formats examples from its own var map rather than
# through a live Click context.
DEFAULT_BENCHNAME = "mybench"
DEFAULT_SITENAME = "shop.example.com"


def typed_address(ctx: typer.Context) -> str | None:
    """The address argument as the operator typed it, or None.

    Mirrors `typer_examples._providers._extract_argv_positionals`: `--help` is eager, so Click
    exits before the address is ever parsed into `ctx.params`, and `sys.argv` is the only place
    the value exists at render time.
    """
    args = list(sys.argv[1:])

    for index, arg in enumerate(args):
        if arg in ("--help", "-h"):
            args = args[:index]
            break

    # `fmx ssl add shop/example.com` -> command_path `fmx ssl add`: drop the leading tokens that
    # are the command itself. The program name is argv[0] and already absent from this slice.
    for token in ctx.command_path.split():
        if args and args[0] == token:
            args = args[1:]

    for arg in args:
        if not arg.startswith("-"):
            return arg

    return None


def _primary_site(bench: str) -> str | None:
    """The site a recorded bench serves, for the site half of an example address."""
    from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_BENCHES_DIRECTORY
    from frappe_manager.site_manager.bench_config import BenchConfig

    config_path = CLI_BENCHES_DIRECTORY / bench / CLI_BENCH_CONFIG_FILE_NAME
    if not config_path.is_file():
        return None
    try:
        config = BenchConfig.import_from_toml(config_path)
        # `primary_site_or_none` answers None on a multi-site bench whose primary is ambiguous;
        # for an example any site the bench really serves beats a placeholder, so the first
        # recorded one stands in. Choosing wrong here costs an edit, not a wrong schema.
        return config.primary_site_or_none() or next(iter(config.sites or {}), None)
    except Exception:
        return None


def example_benchname(ctx: typer.Context) -> str:
    """`{benchname}`: the bench half of the typed address."""
    typed = typed_address(ctx)
    if not typed:
        return DEFAULT_BENCHNAME
    return typed.split("/", 1)[0] or DEFAULT_BENCHNAME


def example_sitename(ctx: typer.Context) -> str:
    """`{sitename}`: the site half typed, else the typed bench's own site."""
    typed = typed_address(ctx)
    if not typed:
        return DEFAULT_SITENAME

    bench, _, site = typed.partition("/")
    if site:
        return site

    return _primary_site(bench) or DEFAULT_SITENAME
