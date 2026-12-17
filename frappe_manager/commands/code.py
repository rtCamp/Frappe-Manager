from typing import Annotated

import typer
from typer_examples import example

from frappe_manager import CONTAINER_BENCH_DIR, DEFAULT_EXTENSIONS
from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchNameArgument
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.bench_config import BenchRuntime
from frappe_manager.site_manager.modules.bench_devtools import CodeEditor
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.callbacks import code_command_extensions_callback


@example(
    "Open the bench in VSCode",
    "{benchname}",
    detail="Always rewrites the frappe container's devcontainer.metadata label first; on the first 'code' run for a bench, or any later run whose --user or --extension differ from last time, that write recreates the running frappe container before VSCode attaches -- this is not a read-only peek.",
    benchname="mybench",
)
@example(
    "Open it with the Frappe debug config",
    "{benchname} --debugger",
    detail="Writes .vscode/tasks.json, launch.json and settings.json into the bench's workspace (into the container instead for an image-mode bench, lost at the next deploy or switch). An existing file with different content is overwritten, with a timestamped backup made first -- your own debug config does not survive this unmodified.",
    benchname="mybench",
)
@example(
    "Add your own extension",
    "{benchname} -e vscodevim.vim",
    detail="An extension list that differs from last time triggers the same label rewrite as the bare call, so adding one extension still recreates the frappe container once.",
    benchname="mybench",
)
def code(
    ctx: typer.Context,
    benchname: BenchNameArgument = None,
    user: Annotated[str, typer.Option(help="User VSCode connects as inside the container.")] = "frappe",
    extensions: Annotated[
        list[str],
        typer.Option(
            "--extension",
            "-e",
            help="Extra VSCode extension to install alongside fmx's defaults, e.g. ms-python.python (repeatable).",
            callback=code_command_extensions_callback,
            show_default=False,
        ),
    ] = DEFAULT_EXTENSIONS,
    force_start: Annotated[
        bool,
        typer.Option("--force-start", "-f", help="Start the bench first if it is not running."),
    ] = False,
    debugger: Annotated[
        bool,
        typer.Option(
            "--debugger",
            "-d",
            help="Write the Frappe debug launch config and install ruff in the container. Workspace directories only.",
        ),
    ] = False,
    workdir: Annotated[
        str,
        typer.Option("--work-dir", "-w", metavar="PATH", help="Directory VSCode opens inside the container."),
    ] = CONTAINER_BENCH_DIR,
    editor: Annotated[
        CodeEditor | None,
        typer.Option(
            "--editor",
            help="Which editor to launch on THIS machine: vscode, zed, or none. Left unset fmx launches VSCode when the 'code' CLI is on PATH and otherwise prepares the bench and tells you how to connect from another machine. 'none' asks for that explicitly, which is what a server wants. 'zed' needs the 'zed' CLI here and a bench whose workspace is on this host: Zed cannot open a container over SSH.",
        ),
    ] = None,
):
    """
    Write fmx's devcontainer config for VSCode and Zed into the bench, then launch an editor and attach it

    Writing is the durable half and always happens: the metadata label covers extensions, the user VSCode runs as, and editor settings, and a .devcontainer/devcontainer.json plus two marker labels let 'zed --dev-container' find this bench's running container instead of building one. Needs the bench up; --force-start starts it.

    Attaching launches the editor on THIS machine. Without the CLI it needs, fmx prepares the bench and tells you how to connect from another one -- for VSCode, Remote-SSH to this host then 'Dev Containers: Attach to Running Container', which is the normal way to use a bench on a server. Zed has no such path: it refuses a dev container from a remote project, so --editor zed only works where Docker itself runs.

    --debugger writes the debug configuration and installs ruff. An image-mode bench has no mounted workspace, so both live inside that container only and are lost on the next deploy or switch, and the Zed half is skipped entirely because there is no host folder to open.
    """

    check_bench_migration_required(benchname)

    services_manager = ctx.obj["services"]
    verbose = ctx.obj["verbose"]

    output = get_global_output_handler()
    bench = Bench.get_object(benchname, services_manager, output_handler=output)

    if bench.bench_config.runtime == BenchRuntime.image:
        output.warning(
            "Image-mode bench has no live-mounted workspace: VSCode edits target the "
            "immutable app image and do not persist. Use this to reproduce+observe only; "
            "ship real code changes with 'fmx bake' then 'fmx switch'.",
        )

    if force_start:
        bench.start()

    bench.attach_to_bench(user=user, extensions=extensions, workdir=workdir, debugger=debugger, editor=editor)
