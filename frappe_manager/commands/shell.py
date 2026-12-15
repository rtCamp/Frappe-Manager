import base64
import os
import sys
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager import BENCH_PYTHON, CONTAINER_BENCH_DIR, CONTAINER_SITES_DIR
from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchSiteArgument
from frappe_manager.output_manager import blocks, get_global_output_handler
from frappe_manager.site_manager import NON_BASH_SUPPORTED_SERVICES
from frappe_manager.site_manager.bench_config import BenchRuntime
from frappe_manager.site_manager.modules.ssh_agent import SSHAgentUnavailableError, ssh_agent_run_args
from frappe_manager.site_manager.site import Bench


def _get_default_user(service: str, user: str | None) -> str | None:
    if service == "frappe" and not user:
        return "frappe"
    return user


def _get_default_shell_path(service: str, shell_path: str | None) -> str:
    if shell_path:
        return shell_path
    return "/bin/bash" if service not in NON_BASH_SUPPORTED_SERVICES else "sh"


def _handle_bench_console(
    bench: Bench,
    benchname: str,
    command: str | None,
    site: str | None,
    user: str | None,
    run: bool,
    output,
    extra_run_args: list[str] | None = None,
) -> None:
    if not site:
        # The bench's own default site, NOT its name. A bench `lc1` serves `lc1.localhost`, so
        # passing the bench name reached frappe as a site and died with "lc1 does not exist.
        # Sites on this bench: * lc1.localhost" -- on the plain `fm shell BENCH --bench-console`
        # form the help describes as landing on the default site.
        site = bench.bench_config.primary_site_or_none() or benchname

    python_code = None

    if command:
        python_code = command
    elif not sys.stdin.isatty():
        python_code = sys.stdin.read()
    else:
        if run:
            exec_cmd = bench.docker_client.compose.docker_compose_cmd + [
                "run",
                "--rm",
                "--entrypoint",
                "/exec-entrypoint.sh",
            ]
            # Use lightweight exec-entrypoint.sh that only handles UID/GID mismatch
            if extra_run_args:
                exec_cmd += extra_run_args
            exec_cmd += ["frappe", "/bin/bash", "-c", f"cd {CONTAINER_BENCH_DIR} && bench --site {site} console"]
        else:
            exec_cmd = bench.docker_client.compose.docker_compose_cmd + ["exec"]
            if user:
                exec_cmd += ["--user", user]
            exec_cmd += ["--workdir", CONTAINER_BENCH_DIR]
            exec_cmd += ["frappe", "bench", "--site", site, "console"]

        with output.handoff():
            os.execvp(exec_cmd[0], exec_cmd)

    frappe_init_wrapper = f"""import sys
import os
os.chdir('{CONTAINER_SITES_DIR}')
sys.path.insert(0, '{CONTAINER_BENCH_DIR}/apps')
import frappe
frappe.init(site='{site}')
frappe.connect()

{python_code}
"""

    encoded_code = base64.b64encode(frappe_init_wrapper.encode()).decode()
    bench_console_cmd = (
        f"FM_EXEC_CODE='{encoded_code}' && echo $FM_EXEC_CODE | base64 -d | {BENCH_PYTHON}"
    )

    exit_code = bench.execute_command("frappe", bench_console_cmd, user, use_run=run, extra_run_args=extra_run_args)
    if exit_code != 0:
        raise typer.Exit(exit_code)


@example(
    "Open a shell in the bench",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Run one command",
    "{benchname} -- bench migrate",
    detail="Everything after -- is joined into one command line and run through the container's shell.",
    benchname="mybench",
)
@example(
    "Run a command against one site of a multi-site bench",
    "{benchname}/shop.example.com -- bench migrate",
    detail="Exports FRAPPE_SITE=shop.example.com, so the bare bench command targets that site instead of whichever one bench use last wrote.",
    benchname="mybench",
)
@example(
    "Pipe a script in",
    "{benchname} <<'EOF'\nbench build --app frappe\nbench clear-cache\nEOF",
    detail="stdin is read as a shell script whenever it is not a terminal.",
    benchname="mybench",
)
@example(
    "Work in the Frappe context",
    "{benchname} --bench-console",
    detail="An IPython console with frappe initialised. With -c or piped input it runs Python instead.",
    benchname="mybench",
)
@example(
    "Use a throwaway container",
    "{benchname} --run -- bench migrate",
    detail="--run goes through 'docker compose run --rm' rather than the bench's own container.",
    benchname="mybench",
)
@example(
    "Use your own ssh keys inside the bench",
    "{benchname} --ssh-agent",
    detail="Forwards the agent already running on your machine for the length of this shell, so git over SSH works without a key ever entering the container. Implies --run.",
    benchname="mybench",
)
def shell(
    ctx: typer.Context,
    address: BenchSiteArgument = None,
    command: Annotated[str | None, typer.Option("-c", "--command", help="Run this command and exit.")] = None,
    user: Annotated[
        str | None,
        typer.Option(
            help="User inside the container. Defaults to frappe on the frappe service, and is ignored with --run.",
            show_default=False,
        ),
    ] = None,
    service: Annotated[str, typer.Option("--service", metavar="SERVICE", help="Container to enter.")] = "frappe",
    shell_path: Annotated[
        str | None,
        typer.Option(metavar="PATH", help="Shell to spawn. Defaults to /bin/bash, or sh on images without bash.", show_default=False),
    ] = None,
    run: Annotated[
        bool, typer.Option(help="Use a throwaway 'docker compose run --rm' container instead of the bench's.")
    ] = False,
    ssh_agent: Annotated[
        bool,
        typer.Option(
            "--ssh-agent",
            help="Forward this machine's ssh agent into the shell, so git over SSH works inside it. Implies --run.",
        ),
    ] = False,
    bench_console: Annotated[
        bool,
        typer.Option(
            "--bench-console",
            help="Enter the Frappe context on the frappe service: bench console interactively, Python from -c or stdin.",
        ),
    ] = False,
):
    """
    Open a shell in one of a bench's containers, or run a command in it

    A command can come from -c, from the arguments after --, or from stdin when stdin is not a terminal, and its exit code becomes fmx's. --bench-console works on the frappe service only: interactively it is bench console, and with -c or piped input it runs Python with frappe already initialised and connected.

    fmx shell BENCH/SITE exports FRAPPE_SITE, so every bare bench command in that shell acts on the site you named. A plain fmx shell BENCH exports nothing and leaves them on the bench's own default_site, which on a bench serving several sites is whichever one bench use last wrote. Name the site when it matters: bench migrate is not a command to aim by guesswork.
    """

    site = ctx.obj.get("site") if ctx.obj else None

    # Pure guard, before any bench lookup: nginx and redis have no site context, so naming
    # one is a user error worth reporting rather than ignoring.
    if site and service != "frappe":
        output_early = get_global_output_handler()
        output_early.error(
            f"--service {service} has no site context: drop the '/{site}' from the address",
            exception=typer.Exit(code=2),
        )

    if command and ctx.args:
        output_early = get_global_output_handler()
        output_early.error(
            "-c cannot be combined with arguments after --: give the command one way",
            exception=typer.Exit(code=2),
        )

    if shell_path is not None and bench_console:
        output_early = get_global_output_handler()
        output_early.error(
            "--shell-path has no effect with --bench-console (the console is bench console "
            "or Python, not a shell): drop one of them",
            exception=typer.Exit(code=2),
        )

    check_bench_migration_required(address)

    assert address is not None

    services_manager = ctx.obj["services"]
    output = get_global_output_handler()
    bench = Bench.get_object(address, services_manager, output_handler=output)

    if bench.bench_config.runtime == BenchRuntime.image:
        output.warning(
            "Image-mode shell is ephemeral: the app image has no workspace mount, "
            "so edits made here do not persist and are lost on the next switch. "
            "Use 'fmx bake' then 'fmx switch' to ship code changes.",
        )

    available_services = bench.get_available_services()
    if service not in available_services:
        output.display_error(f"Service '{service}' not found")
        blocks.fact(output, "Available services", ", ".join(sorted(available_services)))
        raise typer.Exit(2)

    # `--run` always goes through /exec-entrypoint.sh, which gosu-drops to the bench's host
    # UID regardless of which user is given, so `--user` cannot be honoured on this path;
    # forwarding it would make a non-root `docker compose run --user` fail the entrypoint's gosu outright.
    if run and user:
        output.warning(
            f"--user {user} is ignored with --run: the run entrypoint always drops to the bench's "
            "host UID. Drop --run to choose the user."
        )

    extra_run_args: list[str] | None = None
    if ssh_agent:
        if service != "frappe":
            output.error(
                f"--ssh-agent only works on the frappe service, not {service}",
                exception=typer.Exit(code=2),
            )
        try:
            extra_run_args = ssh_agent_run_args()
        except SSHAgentUnavailableError as agent_error:
            output.error(f"--ssh-agent: {agent_error}", exception=typer.Exit(code=2))
        # A mount only exists from a container's birth, so the bench's running container can
        # never gain one: the agent is only reachable through a fresh `run` container.
        if not run:
            run = True
            output.info("Forwarding your ssh agent into a throwaway container; the bench keeps running")

    if bench_console:
        if service != "frappe":
            output.display_error("--bench-console only works with the frappe service")
            raise typer.Exit(2)

        user = _get_default_user(service, user)
        output.stop()
        _handle_bench_console(bench, address, command, site, user, run, output, extra_run_args=extra_run_args)
        return

    output.stop()

    user = _get_default_user(service, user)
    shell_path = _get_default_shell_path(service, shell_path)

    passthrough_args = ctx.args if ctx.args else None
    is_interactive = output.is_interactive()
    has_stdin_data = not sys.stdin.isatty()

    if has_stdin_data and not command and not passthrough_args:
        stdin_commands = sys.stdin.read()
        exit_code = bench.execute_command(
            service, stdin_commands, user, shell_path=shell_path, use_run=run, site=site, extra_run_args=extra_run_args
        )
        if exit_code != 0:
            raise typer.Exit(exit_code)
        return

    if passthrough_args:
        if run:
            exec_cmd = bench.docker_client.compose.docker_compose_cmd + [
                "run",
                "--rm",
                "--entrypoint",
                "/exec-entrypoint.sh",
            ]
            # exec-entrypoint.sh never cds, and the stock image's WORKDIR is /workspace
            # (one level above the bench), so `bench ...` needs the same --workdir exec gets.
            if service == "frappe":
                exec_cmd += ["--workdir", CONTAINER_BENCH_DIR]
            if site:
                exec_cmd += ["--env", f"FRAPPE_SITE={site}"]
            if extra_run_args:
                exec_cmd += extra_run_args
            exec_cmd += [service, shell_path, "-c", " ".join(passthrough_args)]
        else:
            exec_cmd = bench.docker_client.compose.docker_compose_cmd + ["exec"]
            if user:
                exec_cmd += ["--user", user]
            if service == "frappe":
                exec_cmd += ["--workdir", CONTAINER_BENCH_DIR]
            if site:
                exec_cmd += ["--env", f"FRAPPE_SITE={site}"]
            exec_cmd += [service, shell_path, "-c", " ".join(passthrough_args)]

        if is_interactive:
            with output.handoff():
                os.execvp(exec_cmd[0], exec_cmd)
        else:
            command_str = " ".join(passthrough_args)
            exit_code = bench.execute_command(
                service,
                command_str,
                user,
                shell_path=shell_path,
                use_run=run,
                site=site,
                extra_run_args=extra_run_args,
            )
            if exit_code != 0:
                raise typer.Exit(exit_code)
        return

    if command:
        exit_code = bench.execute_command(
            service, command, user, shell_path=shell_path, use_run=run, site=site, extra_run_args=extra_run_args
        )
        if exit_code != 0:
            raise typer.Exit(exit_code)
        return

    bench.shell(service, user, shell_path=shell_path, use_run=run, site=site, extra_run_args=extra_run_args)
