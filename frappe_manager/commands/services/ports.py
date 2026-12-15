"""`fm services ports`: which host ports the global proxy publishes."""

import copy
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands.arguments import JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.services_manager.proxy_recreate import recreate_proxy_or_restore


def _validate_port(output, flag: str, value: int) -> None:
    if not 1 <= value <= 65535:
        output.display_error(f"{flag} {value} is not a port (1-65535)")
        raise typer.Exit(code=2)


def _ports_result(*, applied: bool, http: int, https: int, bind: str | None) -> dict:
    """`applied` is read off which branch actually recreated the proxy, never re-derived from
    whether a container exists: the same flag the command used to decide what to do."""
    return {"applied": applied, "http": http, "https": https, "bind": bind}


@example(
    "Move fmx off a port something else already owns",
    "--http 8080 --https 8443",
    detail="Run this before the first install on a host whose 80/443 are taken: it writes the setting without creating or starting anything.",
)
@example(
    "Keep the origin private behind a local front",
    "--http 8080 --https 8443 --bind 127.0.0.1",
    detail="Only the front can then reach fmx, so a forged X-Forwarded-Proto cannot arrive from anywhere else.",
)
@example(
    "Go back to the standard ports",
    "--http 80 --https 443",
)
def ports(
    ctx: typer.Context,
    http: Annotated[
        int,
        typer.Option(
            "--http",
            metavar="PORT",
            help="Host port published to the proxy's :80. Given together with --https: the proxy publishes both or neither.",
            show_default=False,
        ),
    ],
    https: Annotated[
        int,
        typer.Option(
            "--https",
            metavar="PORT",
            help="Host port published to the proxy's :443. Given together with --http: the proxy publishes both or neither.",
            show_default=False,
        ),
    ],
    bind: Annotated[
        str | None,
        typer.Option(
            "--bind",
            metavar="IP",
            help="Host address to publish on, e.g. 127.0.0.1 to accept only a local front. Absent publishes on every interface.",
            show_default=False,
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Apply to a running stack without asking; the proxy is recreated."),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Publish the global proxy on different host ports, so fmx can share a machine with another web server

    Only the HOST side moves: the proxy keeps listening on 80 and 443 inside its container, because every bench resolves its own domains to that address and a site's server-side calls to itself would otherwise stop working. Redirects fmx writes pick the new port up from one generated file.

    On a host with no services yet this writes the setting and exits, creating nothing -- that is what makes it usable on a machine whose first install cannot get past a busy port. Where the stack already exists the ports are applied and the proxy is recreated, which is a brief outage for every bench on the host.

    Let's Encrypt HTTP-01 needs port 80 reachable at the public name, so moving off 80 means using --challenge dns01, --dev or --custom for certificates fmx issues.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    _validate_port(output, "--http", http)
    _validate_port(output, "--https", https)
    if http == https:
        output.display_error("--http and --https cannot be the same port")
        raise typer.Exit(code=2)

    fm_config = FMConfigManager.import_from_toml()
    # The state a failed apply must restore: read before `_record_ports()` or `apply_proxy_ports`
    # (which mutates the in-memory compose yml) can change either.
    old_http, old_https, old_bind = fm_config.proxy.http_port, fm_config.proxy.https_port, fm_config.proxy.bind
    # Deliberately NOT written yet. `prompt_ask` raises on a non-interactive host, so recording the
    # ports up here left a refused run with fm_config.toml naming ports the proxy is not on -- the
    # command said it could not proceed and had already changed the answer. Each terminal path
    # below records it once it knows the outcome.
    def _record_ports() -> None:
        fm_config.proxy.http_port = http
        fm_config.proxy.https_port = https
        fm_config.proxy.bind = bind
        fm_config.export_to_toml()

    where = f"{bind}:" if bind else ""
    target = f"{where}{http} (http) and {where}{https} (https)"
    old_where = f"{old_bind}:" if old_bind else ""
    old_target = f"{old_where}{old_http} (http) and {old_where}{old_https} (https)"

    services = ctx.obj.get("services") if ctx.obj else None
    if services is None or not services.compose_path.exists():
        # No stack yet: writing the setting is the whole job. This command is exempt from the
        # first-install path precisely so it can run here -- on a host whose install fails on a
        # busy port, creating the stack to change the port would fail for the port being busy.
        _record_ports()
        output.effect(f"Recorded: proxy publishes on {target}")
        output.print("No global services yet; the next command creates them on these ports")
        if output.wants_structured_data:
            output.print_data(_ports_result(applied=False, http=http, https=https, bind=bind))
        return

    # Read before `apply_proxy_ports` mutates the in-memory compose yml, so a failed recreate
    # can put the proxy's published ports back exactly as they were on disk.
    old_compose_yml = copy.deepcopy(services.compose_file_manager.yml)

    if not services.apply_proxy_ports(http=http, https=https, bind=bind):
        _record_ports()
        output.print(f"Already published on {target}; nothing to apply")
        if output.wants_structured_data:
            output.print_data(_ports_result(applied=False, http=http, https=https, bind=bind))
        return

    if not yes:
        output.warning(
            f"Applying {target} recreates the global proxy: every bench on this host is briefly unreachable."
        )
        choice = output.prompt_ask(
            prompt="Recreate the proxy now? (default: no)",
            choices=["yes", "no"],
            default="no",
            required_flag="--yes or -y",
        )
        if choice != "yes":
            _record_ports()
            services.compose_file_manager.write_to_file()
            output.effect(
                f"Saved {target}; run 'fmx services restart nginx-proxy --recreate' to apply it.", emoji_code=""
            )
            if output.wants_structured_data:
                output.print_data(_ports_result(applied=False, http=http, https=https, bind=bind))
            return

    def _restore_ports() -> None:
        fm_config.proxy.http_port = old_http
        fm_config.proxy.https_port = old_https
        fm_config.proxy.bind = old_bind
        fm_config.export_to_toml()
        services.compose_file_manager.yml = old_compose_yml
        services.compose_file_manager.write_to_file()

    _record_ports()
    services.compose_file_manager.write_to_file()
    services.set_forwarded_trust_conf()
    # Recreate, not restart: a published port is fixed when the container is created.
    recreate_proxy_or_restore(
        services,
        output,
        new_target=f"ports {target}",
        old_target=f"ports {old_target}",
        restore=_restore_ports,
    )
    output.effect(f"Proxy recreated on {target}")

    if output.wants_structured_data:
        output.print_data(_ports_result(applied=True, http=http, https=https, bind=bind))

    if http != 80:
        output.print(
            "Port 80 is no longer fmx's, so Let's Encrypt HTTP-01 cannot reach it: use --challenge dns01, --dev or --custom",
            emoji_code="",
        )
