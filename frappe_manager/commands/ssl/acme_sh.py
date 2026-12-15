import os

import typer
from typer_examples import example

from frappe_manager.output_manager import blocks
from frappe_manager.utils.subprocess import stream_command_output

from .helpers import get_output_handler


@example(
    "Show acme.sh's own help",
    "",
)
@example(
    "List the certificates acme.sh holds",
    "--list",
)
@example(
    "Inspect one certificate",
    "--info -d example.com",
)
@example(
    "Force a renewal acme.sh's own way",
    "--renew -d example.com --force",
    detail="Bypasses fmx's not-due check and its bookkeeping. fmx ssl renew --force is the supported route.",
)
def acmesh_passthrough(
    ctx: typer.Context,
):
    """
    Run the bundled acme.sh directly, against fmx's certificate home

    An escape hatch for inspection and recovery. fmx does not see what you change this way, so use fmx ssl add, renew and remove for normal work.

    acme.sh is installed the first time fmx ssl add issues a Let's Encrypt certificate, and this command refuses to run until then. An fmx ssl add --dev certificate comes from fmx's own CA and does not install it.
    """
    args = ctx.args

    services_manager = ctx.obj["services"]
    output = get_output_handler(ctx)

    global_proxy_storage = services_manager.proxy_storage
    ssl_dir = global_proxy_storage.dirs.ssl.host
    acmesh_home = ssl_dir / "acmesh" / ".acme.sh"
    acmesh_bin = acmesh_home / "acme.sh"

    if not acmesh_bin.exists():
        output.display_error("acme.sh is not installed yet")
        # print, not info: this is the one thing to do about the error just displayed, and before
        # `-v` reached the renderer it never appeared at all.
        blocks.hint(output, "fmx ssl add <benchname>/<domain>", because="installs acme.sh first")
        raise typer.Exit(1)

    cmd = [str(acmesh_bin), "--home", str(acmesh_home)]

    if not args:
        cmd.append("--help")
    else:
        cmd.extend(args)

    env = os.environ.copy()
    env["LE_WORKING_DIR"] = str(acmesh_home)

    output.change_head("Running acme.sh")
    output.info(f"Command: acme.sh {' '.join(args or ['--help'])}")
    output.info(f"Home: {acmesh_home}")
    output.print("")

    exit_code_holder = [0]

    def stream_with_exit_tracking():
        """Generator that tracks exit code while yielding output."""
        for source, line in stream_command_output(cmd, env=env, cwd=None):
            if source == "exit_code":
                exit_code_holder[0] = int(line.decode())
            yield source, line

    for source, line in stream_with_exit_tracking():
        if source in ("stdout", "stderr"):
            output.relay(line.decode(), stream=source)

    if exit_code_holder[0] != 0:
        output.print("")
        output.display_error(f"acme.sh exited with code {exit_code_holder[0]}")
        raise typer.Exit(exit_code_holder[0])
    output.info("")
    output.info("Command completed successfully", emoji_code=":white_check_mark:")
