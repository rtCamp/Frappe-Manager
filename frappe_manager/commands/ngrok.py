from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchServedDomainArgument
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.ngrok import create_tunnel
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.output_manager.context_managers import spinner, temporary_stop
from frappe_manager.site_manager.exceptions import BenchNotRunning
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.site import resolve_known_name


@example(
    "Tunnel a running bench",
    "{benchname}",
    detail="Needs the bench already running and an ngrok auth token already available from --auth-token, NGROK_AUTHTOKEN or fmx's saved config; with none of those it refuses with exit 2 instead of prompting for one.",
    benchname="mybench",
)
@example(
    "Supply a token and remember it",
    "{benchname} --auth-token 2abcXYZ --save-token",
    detail="--save-token writes this token into fmx's config so later runs need no token at all; leave both --save-token and --no-save-token off and fmx prompts once a new or different token arrives, which --non-interactive turns into a refusal naming the flag.",
    benchname="mybench",
)
@example(
    "Tunnel one alias of a multi-domain bench",
    "{benchname}/shop.example.com",
    detail="Forwards a public ngrok URL straight to shop.example.com with no authentication of its own -- anyone with the link reaches the bench, so pair with fmx auth first if it should stay restricted. The tunnel then runs until stopped: Ctrl+C closes it and exits 130, never 0.",
    benchname="mybench",
)
def ngrok(
    ctx: typer.Context,
    address: BenchServedDomainArgument = None,
    auth_token: Annotated[
        str | None,
        typer.Option(
            "--auth-token",
            "-t",
            help="ngrok auth token. Falls back to the one saved in fmx's config.",
            envvar="NGROK_AUTHTOKEN",
        ),
    ] = None,
    save_token: Annotated[
        bool | None,
        typer.Option(
            "--save-token/--no-save-token",
            help="Save this token to fmx's config for later runs, or leave the config alone. fmx asks when a new token arrives and neither flag is passed.",
        ),
    ] = None,
):
    """
    Expose a running bench on a public ngrok URL.

    The tunnel rewrites the Host header on every request, so it reaches exactly one of the bench's hostnames: fmx ngrok BENCH/DOMAIN reaches that one, and a bare fmx ngrok BENCH reaches the bench's primary site. A bench serving several sites needs the domain named, because one tunnel cannot answer for all of them.

    Needs an ngrok auth token: pass --auth-token, set NGROK_AUTHTOKEN, or save one in fmx's config.
    """
    check_bench_migration_required(address)

    services_manager = ctx.obj["services"]
    verbose = ctx.obj["verbose"]

    output = get_global_output_handler()
    bench = Bench.get_object(address, services_manager, output_handler=output)

    if not bench.running:
        raise BenchNotRunning(bench_name=bench.name)

    # The one hostname this tunnel answers for. Checked here rather than in the callback because the
    # refusal can name what the bench actually serves only with the config loaded.
    requested = ctx.obj.get("domain") if ctx.obj else None
    served = list(bench.bench_config.domains)
    if requested:
        resolved = resolve_known_name(requested, served)
        if resolved is None:
            output.display_error(
                f"bench '{bench.name}' does not serve '{requested}'. It serves {', '.join(repr(d) for d in served)}."
            )
            raise typer.Exit(2)
        requested = resolved
    tunnel_host = requested or bench.primary_domain

    fm_config_manager: FMConfigManager = ctx.obj["fm_config_manager"]

    with spinner(output, "Setting up ngrok tunnel"):
        if not auth_token and fm_config_manager.ngrok_auth_token:
            auth_token = fm_config_manager.ngrok_auth_token
            output.info("Using ngrok auth token from config file", emoji_code=":key:")
        elif not auth_token:
            output.display_error(
                "Ngrok auth token is required. Please provide it with --auth-token or set NGROK_AUTHTOKEN environment variable.",
            )
            raise typer.Exit(2)

        # Guarded on "different from what is stored", not "nothing is stored": narrowing this to
        # only "nothing stored" would silently discard an explicit --save-token replacement token.
        if auth_token != fm_config_manager.ngrok_auth_token:
            if fm_config_manager.ngrok_auth_token:
                output.print("Replacing saved auth token", emoji_code=":new:")

            if save_token is None:
                with temporary_stop(output):
                    should_save = output.prompt_ask(
                        prompt="Do you want to save the ngrok auth token in config for future use?",
                        choices=["yes", "no"],
                        required_flag="--save-token or --no-save-token",
                    )
            else:
                should_save = "yes" if save_token else "no"

            if should_save == "yes":
                fm_config_manager.ngrok_auth_token = auth_token
                fm_config_manager.export_to_toml()
                output.effect("Saved ngrok auth token to config", emoji_code=":white_check_mark:")

        output.info(f"Creating ngrok tunnel for {tunnel_host}", emoji_code=":link:")

        # No local except: `create_tunnel` raises NgrokTunnelError with the token already removed,
        # and main.py's handler renders it once. Catching to re-print produced the SAME raw text
        # three times -- here, inside create_tunnel, and again as "Unexpected Error".
        create_tunnel(tunnel_host, auth_token)
