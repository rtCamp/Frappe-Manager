"""Services subcommands for the global stack shared by every bench."""

import typer
from typer_examples import install

from frappe_manager.commands.gating import FMCommand
from frappe_manager.commands.services.info import info as info_services
from frappe_manager.commands.services.migrate import migrate_services
from frappe_manager.commands.services.ports import ports as ports_services
from frappe_manager.commands.services.prune import prune_services
from frappe_manager.commands.services.restart import restart_services
from frappe_manager.commands.services.shell import shell_services
from frappe_manager.commands.services.start import start_services
from frappe_manager.commands.services.stop import stop_services
from frappe_manager.commands.services.trusted_proxies import (
    clear as clear_trusted_proxies,
)
from frappe_manager.commands.services.trusted_proxies import (
    set_trusted,
    trusted_proxies_app,
)
from frappe_manager.commands.services.trusted_proxies import (
    status as trusted_proxies_status,
)

services_app = typer.Typer(no_args_is_help=True, rich_markup_mode="rich")

install(services_app)

services_app.command(name="info")(info_services)
services_app.command(name="migrate")(migrate_services)
# `cls=FMCommand`, not bare `no_args_is_help`: on its own that prints the whole help page and
# exits 2 with no error line anywhere in it, so `fmx services start` answered a missing argument
# with a wall of text that never says what is missing. FMCommand raises the missing-argument
# error the rest of the CLI raises.
services_app.command(name="start", cls=FMCommand, no_args_is_help=True)(start_services)
services_app.command(name="stop", cls=FMCommand, no_args_is_help=True)(stop_services)
services_app.command(name="restart", cls=FMCommand, no_args_is_help=True)(restart_services)
services_app.command(name="shell", cls=FMCommand, no_args_is_help=True)(shell_services)
services_app.command(name="ports", cls=FMCommand, no_args_is_help=True)(ports_services)
services_app.add_typer(trusted_proxies_app, name="trusted-proxies", help="Which proxies in front of fmx may speak for the client.")
trusted_proxies_app.command(name="status")(trusted_proxies_status)
# No `no_args_is_help`: this command has no required positional for FMCommand's missing-argument
# error to name, and its body already refuses a bare run with the sentence that helps -- "pass
# --local, --cdn cloudflare and/or --trust CIDR". A help page would bury it.
trusted_proxies_app.command(name="set")(set_trusted)
trusted_proxies_app.command(name="clear")(clear_trusted_proxies)
services_app.command(name="prune")(prune_services)
