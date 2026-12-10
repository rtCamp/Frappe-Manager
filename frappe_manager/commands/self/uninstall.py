"""`fm self uninstall`: remove everything fm put on this host."""

import shutil
import subprocess
from pathlib import Path
from typing import Annotated

import typer
from typer_examples import example

from frappe_manager import CLI_DIR
from frappe_manager.commands.arguments import JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.docker import DockerClient
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.output_manager import get_global_output_handler, spinner
from frappe_manager.ssl_manager.trust_store_manager import TrustStoreManager
from frappe_manager.utils.prune import format_size
from frappe_manager.utils.uninstall import Scope, TeardownPlan, plan_teardown


def _print_plan(output, plan: TeardownPlan, *, keep_backups: bool, keep_images: bool) -> None:
    if plan.benches:
        output.print(f"Benches  : {len(plan.benches)}  {', '.join(plan.benches)}", emoji_code="")
    if plan.incomplete:
        output.print(
            f"Partial  : {len(plan.incomplete)}  {', '.join(plan.incomplete)}  (never finished creating)",
            emoji_code="",
        )
    if plan.containers:
        output.print(f"Container: {len(plan.containers)}", emoji_code="")
        for name in plan.containers:
            output.print(f"rm          {name}", emoji_code="", prefix="  ")
    if plan.networks:
        output.print(f"Networks : {len(plan.networks)}", emoji_code="")
        for name in plan.networks:
            output.print(f"network rm  {name}", emoji_code="", prefix="  ")
    for name, benches in plan.networks_in_use:
        output.print(f"Kept     : {name}  (bench(es) still on it: {', '.join(benches)})", emoji_code="")
    if plan.volumes:
        output.print(f"Volumes  : {len(plan.volumes)}  (data inside them is gone for good)", emoji_code="")
        for name in plan.volumes:
            output.print(f"volume rm   {name}", emoji_code="", prefix="  ")
    if plan.rollback_volumes:
        output.print(
            f"Volumes  : {len(plan.rollback_volumes)}  (engine-upgrade rollback copies, data inside them is gone for good)",
            emoji_code="",
        )
        for name in plan.rollback_volumes:
            output.print(f"volume rm   {name}", emoji_code="", prefix="  ")
    if plan.legacy_volumes:
        output.print(
            f"Volumes  : {len(plan.legacy_volumes)}  (pre-1.0.0 database, kept until now as its own rollback path)",
            emoji_code="",
        )
        for name in plan.legacy_volumes:
            output.print(f"volume rm   {name}", emoji_code="", prefix="  ")
    if plan.paths:
        output.print(f"Files    : {format_size(plan.total_size)}", emoji_code="")
        for entry in plan.paths:
            suffix = "  (needs sudo)" if entry.privileged else ""
            output.print(f"delete      {entry.path}  ({format_size(entry.size)}){suffix}", emoji_code="", prefix="  ")
    if plan.images:
        output.print(f"Images   : {len(plan.images)}", emoji_code="")
        for image in plan.images:
            output.print(f"rmi         {image}", emoji_code="", prefix="  ")
    elif not keep_images:
        output.print("Images   : none of fmx's images are present", emoji_code="")
    if plan.trust:
        output.print("Trust    : fmx's dev CA is removed from", emoji_code="")
        for entry in plan.trust:
            suffix = "  (needs sudo)" if entry.privileged else ""
            output.print(f"untrust     {entry.store}: {entry.location}{suffix}", emoji_code="", prefix="  ")

    if keep_backups:
        # CLI_DIR, not a literal: FRAPPE_MANAGER_HOME moves fm's home, and every other line in
        # this plan prints a resolved path. A hardcoded ~/frappe would name a directory that
        # does not exist on such a host, in the one line that claims something SURVIVES.
        output.print(f"Kept     : {CLI_DIR / 'backups'}", emoji_code="")
    if keep_images:
        output.print("Kept     : fmx's docker images (--keep-images)", emoji_code="")
    # An image another project's container runs is not fm's to delete, and `rmi -f` would untag
    # it out from under a stopped container. Name the holder: that is what makes it checkable.
    for image, container in plan.images_in_use:
        output.print(f"Kept     : {image}  (container '{container}' still uses it)", emoji_code="")


def _plan_data(plan: TeardownPlan, *, keep_backups: bool, keep_images: bool) -> dict:
    """The `--dry-run --json` payload: the same `plan` fields `_print_plan` renders as prose,
    split into what goes (`removed`) and what the flags leave behind (`kept`)."""
    return {
        "kind": "plan",
        "removed": {
            "benches": plan.benches,
            "incomplete": plan.incomplete,
            "containers": plan.containers,
            "networks": plan.networks,
            "volumes": plan.volumes,
            "rollback_volumes": plan.rollback_volumes,
            "legacy_volumes": plan.legacy_volumes,
            "paths": [
                {"path": str(entry.path), "bytes": entry.size, "privileged": entry.privileged}
                for entry in plan.paths
            ],
            "total_bytes": plan.total_size,
            "images": plan.images,
            "trust": [
                {"store": entry.store, "location": entry.location, "privileged": entry.privileged}
                for entry in plan.trust
            ],
        },
        "kept": {
            "backups": str(CLI_DIR / "backups") if keep_backups else None,
            "images": keep_images,
            "networks_in_use": [{"network": name, "benches": benches} for name, benches in plan.networks_in_use],
            "images_in_use": [{"image": image, "container": container} for image, container in plan.images_in_use],
        },
    }


def _container_rm(docker, image: str, path: Path) -> bool:
    """Delete `path` from inside a root container, mounting only its PARENT.

    The way out on a host where the operator is in the docker group and has no sudo -- which is
    the same privilege either way, since that group can already mount / into a container.
    """
    try:
        result = docker.run(
            image=image,
            command=f"-rf /fm-target/{path.name}",
            # `rm` itself, not a shell: "/bin/sh -c" as an entrypoint is ONE argv word, and docker
            # stats it as a filename (exit 127, no such file).
            entrypoint="rm",
            volume=[f"{path.parent}:/fm-target"],
            user="0:0",
            rm=True,
            pull="never",
        )
        return result.exit_code == 0 and not path.exists()
    except Exception:
        return False


def _scratch_image(docker, plan: TeardownPlan) -> str | None:
    """An image already on this host, to lend `_container_rm` a filesystem. Never pulled: a
    teardown must not reach the network, and a host with no images has nothing to borrow."""
    if docker is None:
        return None
    if plan.images:
        return plan.images[0]
    local = [f"{image.get('Repository', '')}:{image.get('Tag', '')}" for image in docker.images()]
    return next((ref for ref in local if "<none>" not in ref), None)


def _remove_path(path: Path, failures: list[str], *, docker=None, image: str | None = None) -> None:
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError as e:
        # mariadb's data directory and nginx-proxy's cache are bind mounts the containers created
        # as root, so a plain rmtree hits EACCES. fmx refuses to run as root itself (main.py), so
        # the escalation is a sudo child, the same way the dev-CA tier already removes its anchor.
        # Leaving the husk behind is not cosmetic: a services directory with no compose file in it
        # made the next `fmx create` refuse with "global services has taken a down".
        # `-n` because stderr is captured: a sudo that wants a password would print its prompt
        # into that buffer and wait on a tty the operator sees nothing on, so a teardown would
        # look hung mid-run. Refusing immediately hands the path to the container tier below,
        # which is the case that tier exists for.
        result = subprocess.run(["sudo", "-n", "rm", "-rf", str(path)], capture_output=True, text=True, check=False)  # noqa: S603, S607
        if result.returncode == 0 and not path.exists():
            return
        if docker is not None and image and _container_rm(docker, image, path):
            return
        detail = result.stderr.strip() or e
        failures.append(f"{path}: {detail}. Remove it with: sudo rm -rf {path}")


@example(
    "See everything that would be removed, change nothing",
    "--dry-run",
    detail="The plan names every bench, container, network, volume, path, image and trust store, with sizes. Read it before running the real thing.",
)
@example(
    "Remove every trace of fmx from this host",
    "",
    detail="Prints the same plan, then asks for the word 'uninstall' typed back.",
)
@example(
    "Start over with a clean slate, keep the host set up",
    "--only benches",
    detail="Destroys every bench and its databases; the shared services, fmx's config and its images stay, so the next 'fmx create' does not re-pull or re-provision anything.",
)
@example(
    "Remove fmx but keep the images for a reinstall",
    "--keep-images --keep-backups",
    detail="Keeps fmx's images and the stock mariadb/postgres/redis/proxy set, so reinstalling costs no pull, and the backups directory survives to be restored into the new install.",
)
@example(
    "Untrust the dev CA on a host where ~/frappe was already deleted by hand",
    "--only trust",
    detail="A root CA outlives the directory its key lived in: deleting ~/frappe leaves your browsers and keychain trusting a CA nobody controls any more. Needs neither docker nor a readable fmx config.",
)
def uninstall(
    only: Annotated[
        list[Scope] | None,
        typer.Option(
            "--only",
            help="Act on these tiers only (repeatable): benches, services, host, trust. Default: all four.",
            show_default=False,
        ),
    ] = None,
    keep_images: Annotated[
        bool,
        typer.Option("--keep-images", help="Leave every docker image fmx pulled or built on disk (fmx's own and the stock mariadb/postgres/redis/nginx-proxy/mailpit/adminer set)."),
    ] = False,
    keep_backups: Annotated[
        bool,
        typer.Option("--keep-backups", help="Leave the backups directory in fmx's home (~/frappe/backups by default) on disk."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Uninstall without asking, including the typed confirmation."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the plan and exit without removing anything; never prompts."),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Remove everything fmx put on this host: benches, shared services, its own files, and its dev CA.

    This destroys every bench and every database in fmx's own mariadb and postgres, with no undo and no backup taken. A schema on a database server fmx does not own is never touched, and neither is any data outside the four tiers below.

    What each --only tier owns, by where the state actually lives (paths below assume fmx's default home; FRAPPE_MANAGER_HOME moves all of it, and the plan always prints resolved paths):
    - benches   ~/frappe/benches/<bench>, its containers, network and volumes
    - services  ~/frappe/services, the shared db/proxy containers and volumes
    - host      the rest of ~/frappe, ~/.cache/fm, and every image fmx pulled or built
    - trust     fmx's dev root CA, in the OS and browser trust stores

    So 'host' is fmx's own files (fm_config.toml, logs, locks, backups) plus the cache directory outside ~/frappe that a hand-rolled cleanup always misses, and its images, which belong to the machine rather than to any one bench. And 'trust' is the tier that outlives 'rm -rf ~/frappe': a root CA whose private key sat in a deleted directory stays trusted by your browser forever. That tier is also why this command needs neither docker nor a config fmx can still parse.

    'services' removes the shared frontend/backend networks too, but only once nothing is still plugged into them: a bench not also being torn down in the same run keeps its containers on them, so the plan lists those networks as kept and names the bench. Run '--only benches' first (or '--only benches --only services' together) to take the networks down with it.

    Plan-first: every object in scope is listed with its size before anything happens, then one typed confirmation covers all of it, and --dry-run stops after the plan. Everything fmx made is included by default, its images with it; --keep-images and --keep-backups opt back out. The image set is read from fmx's own compose templates and from the containers being removed, not guessed from a name, so mariadb, redis, nginx-proxy, mailpit, adminer and postgres go too -- except any image some other container on this host still runs, which is kept and named in the plan.

    fmx's own package is not uninstalled here: the command to do that is printed at the end, because a running process cannot reliably delete the environment it is executing from.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)
    scopes = set(only) if only else set(Scope)

    docker = DockerClient()
    if not docker.server_running():
        # Files and trust stores are still removable, and a host whose docker is already gone is
        # exactly where the leftovers would otherwise be permanent.
        output.warning("Docker is not running: containers, networks, volumes and images will be left as they are.")
        docker = None

    with spinner(output, "Reading what fmx has on this host"):
        plan = plan_teardown(docker, scopes, keep_backups=keep_backups, include_images=not keep_images)

    if plan.is_empty():
        if output.wants_structured_data:
            output.print_data(_plan_data(plan, keep_backups=keep_backups, keep_images=keep_images))
        output.print("Nothing of fmx's is on this host.", emoji_code="")
        return

    output.warning("This removes the following, permanently:")
    _print_plan(output, plan, keep_backups=keep_backups, keep_images=keep_images)

    if dry_run:
        if output.wants_structured_data:
            output.print_data(_plan_data(plan, keep_backups=keep_backups, keep_images=keep_images))
        output.print("Nothing was changed.", emoji_code="")
        return

    if not yes:
        # A y/N cannot catch the wrong-terminal accident, and this is wider than `fm delete`,
        # which already demands a typed name for a single bench.
        typed = output.prompt_ask(
            prompt="Type 'uninstall' to confirm (anything else aborts)",
            required_flag="--yes or -y",
        )
        if typed.strip() != "uninstall":
            output.print("Aborted; nothing was removed.", emoji_code=":x:")
            raise typer.Exit(1)

    failures: list[str] = []
    # Counted here rather than at each block: every counter below lives inside its own `if`,
    # so a result built from them would hit an unbound name on any host missing that scope.
    removed_counts = {"containers": 0, "volumes": 0, "networks": 0, "images": 0, "trust_stores": 0, "bytes": 0}

    if docker is not None and plan.containers:
        removed_containers = 0
        with spinner(output, "Removing containers"):
            for name in plan.containers:
                output.change_head(f"Removing container {name}")
                try:
                    docker.rm(name, force=True, volumes=True, stream=False)
                    removed_containers += 1
                except Exception as e:
                    failures.append(f"container {name}: {e}")
        # What WENT, not what was planned: reporting len(plan.containers) told the operator eight
        # were removed while three of them sat in `failures` printed directly below.
        output.effect(f"Removed {removed_containers} container(s)")
        removed_counts["containers"] = removed_containers

    # After the containers, never before: docker refuses to remove a volume or a network that is
    # still referenced, and `docker rm -v` above only took the anonymous ones.
    all_volumes = plan.volumes + plan.rollback_volumes + plan.legacy_volumes
    if docker is not None and all_volumes:
        removed_volumes = 0
        with spinner(output, "Removing volumes"):
            for name in all_volumes:
                output.change_head(f"Removing volume {name}")
                if docker.volume_rm(name):
                    removed_volumes += 1
                else:
                    failures.append(f"volume {name}: could not be removed")
        output.effect(f"Removed {removed_volumes} volume(s)")
        removed_counts["volumes"] = removed_volumes

    if docker is not None and plan.networks:
        removed_networks = 0
        with spinner(output, "Removing networks"):
            for network in plan.networks:
                output.change_head(f"Removing network {network}")
                if docker.network_rm(network):
                    removed_networks += 1
                else:
                    failures.append(f"network {network}: could not be removed")
        output.effect(f"Removed {removed_networks} network(s)")
        removed_counts["networks"] = removed_networks

    if plan.paths:
        freed = 0
        # Files go before images, so an image from the plan is still on disk to lend the fallback
        # removal a root filesystem.
        scratch = _scratch_image(docker, plan)
        with spinner(output, "Removing files"):
            for entry in plan.paths:
                output.change_head(f"Removing {entry.path} ({format_size(entry.size)})")
                before = len(failures)
                _remove_path(entry.path, failures, docker=docker, image=scratch)
                if len(failures) == before:
                    freed += entry.size
        # Summing only the entries that survived _remove_path: plan.total_size counted the
        # root-owned mariadb directory -- the documented failure -- as space reclaimed.
        output.effect(f"Removed {format_size(freed)} of files")
        removed_counts["bytes"] = freed

    # CLI_DIR itself only goes when nothing was asked to be kept inside it; --only and
    # --keep-backups both leave a populated tree that must survive.
    if CLI_DIR.exists() and scopes == set(Scope) and not keep_backups and not any(CLI_DIR.iterdir()):
        _remove_path(CLI_DIR, failures)

    if docker is not None and plan.images:
        removed_images = 0
        with spinner(output, "Removing images"):
            for image in plan.images:
                output.change_head(f"Removing image {image}")
                try:
                    docker.rmi(image, force=True, stream=False)
                    removed_images += 1
                except Exception as e:
                    failures.append(f"image {image}: {e}")
        output.effect(f"Removed {removed_images} image(s)")
        removed_counts["images"] = removed_images

    if plan.trust:
        removed, trust_failures = TrustStoreManager(output).uninstall()
        failures += trust_failures
        if removed:
            output.effect(f"Removed fmx's dev CA from {len(removed)} trust store(s)")
            removed_counts["trust_stores"] = len(removed)

    teardown = {
        "removed": removed_counts,
        # Not "nothing to remove": a false flag means the daemon was unreachable and every
        # container, volume, network and image was skipped wholesale rather than removed.
        "docker": docker is not None,
    }

    if failures:
        for failure in failures:
            output.display_error(failure)
        # The SAME facts, on the error envelope rather than a success one. Emitting them through
        # `print_data` here reported `ok: true` beside exit 1, and -- because a command that has
        # already answered is never answered twice -- it also suppressed the failure envelope, so
        # a caller branching on `ok` read a half-finished teardown as a success.
        raise FrappeManagerException(
            "Some things could not be removed.",
            suggestions=[*failures, "Re-run once whatever holds them is stopped."],
            details={**teardown, "failures": failures},
        )

    if output.wants_structured_data:
        # No `kind` here: it discriminates the two DRY-RUN shapes, plan and config, which both
        # describe something that has not happened. A real result needs none -- `ok` already says
        # the run finished, and a field that appears on some results teaches a reader nothing.
        output.print_data({**teardown, "failures": []})

    if scopes == set(Scope):
        if docker is None:
            # Not "gone": with no docker daemon every container, volume, network and image block
            # was skipped wholesale rather than failing, so `failures` is empty and the clean-host
            # line would print over objects that are all still there.
            output.warning(
                "fmx's files are gone, but docker was unreachable: its containers, volumes, "
                "networks and images were not touched. Re-run this with docker running to remove them."
            )
        else:
            output.effect("fmx's state is gone from this host.", emoji_code=":wastebasket:")
        output.print(_package_removal_hint(), emoji_code="", soft_wrap=True, highlight=False)


def _package_removal_hint() -> str:
    """The command that removes the fm package itself, for the installer actually in use."""
    from frappe_manager.utils.helpers import _running_from_uv_tool

    if _running_from_uv_tool():
        return "To remove fmx itself:\n  uv tool uninstall frappe-manager"
    return "To remove fmx itself:\n  pip uninstall frappe-manager"
