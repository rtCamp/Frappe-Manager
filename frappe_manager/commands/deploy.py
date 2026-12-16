from pathlib import Path
from typing import Annotated, Literal

import typer
from typer_examples import example

from frappe_manager.commands.arguments import (
    JsonFieldsOption,
    JsonResultOption,
    RequiredBenchNameArgument,
    _apply_fields,
)
from frappe_manager.docker import DockerException
from frappe_manager.output_manager import blocks, get_global_output_handler, spinner
from frappe_manager.site_manager.bench_config import BenchRuntime, SwitchConfig
from frappe_manager.site_manager.modules.deploy_orchestrator import (
    DeployError,
    DeployOrchestrator,
    StaleRollbackDigestError,
)
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.helpers import ImageRef
from frappe_manager.utils.process_lock import bench_lock


def _load_image_bench(ctx: typer.Context, benchname: str) -> Bench:
    services_manager = ctx.obj["services"]
    output = get_global_output_handler()
    bench = Bench.get_object(benchname, services_manager, output_handler=output)
    if bench.bench_config.runtime != BenchRuntime.image:
        output.display_error(
            f"Bench '{benchname}' is not image runtime. Runtime is fixed at create time: an image "
            "bench is created with 'fmx create NAME --runtime image --app-image REPO:TAG', and an "
            "editable copy of an image's workspace is 'fmx create NAME --apps-from REPO:TAG'.",
        )
        raise typer.Exit(1)
    return bench


def _switch_target_shape_error(image: str) -> str | None:
    """Why ``image`` cannot be a switch target, or ``None`` when it is a valid reference.

    Docker has two words and they are not interchangeable: a REPOSITORY
    (``ghcr.io/acme/app``) names where an image lives, an image REFERENCE adds the version,
    a ``:tag`` or an ``@digest``. Both are accepted, and a digest is the one production
    should prefer: a tag can be moved under a running bench, a digest cannot.

    A value with no version is reported as the repository it is. Which MISTAKE produced it
    is deliberately not guessed: a single bare word is as likely a tag the operator passed
    alone as it is a Docker Hub repository (``nginx`` is a real one), and a wrong guess sends
    the reader after the wrong half of their command.
    """
    if not ImageRef.parse(image).is_pinned:
        return (
            f"'{image}' is a repository, not an image reference: it names no version, so fmx "
            f"cannot tell which build to deploy. An image reference is a repository plus a "
            f"version, e.g. ghcr.io/acme/mybench:v15.2.1 or "
            f"ghcr.io/acme/mybench@sha256:3f8a... If you passed a tag on its own, pass the "
            f"repository with it."
        )
    return None


def _exact_rollback_target(record, tag_image: str, docker, benchname: str | None, *, parked: bool = False) -> str:
    """``repo@sha256:...`` for ``tag_image`` when that is the exact thing ``record`` deployed.

    Shared by both ways back: ``--previous``, and the parked branch that returns to what an
    unfinished switch started from. Both used to name a reference alone, so once a moving tag was
    republished over its local copy either could hand back the NEW bytes and report a rollback.

    A record with no digest (written before fmx recorded one, or an image never pushed) returns
    the tag unchanged and silently: that is every record on an existing host. A digest that no
    longer resolves refuses rather than falling back, because the fallback is the exact thing a
    rollback is trying to escape.

    ``parked`` changes only what the refusal SUGGESTS. A parked bench rejects an explicit image
    outright (see the unfinished-switch guard below), so offering one there names two commands
    the next guard refuses, leaving the operator with no accepted move at all and an
    `app_digest` to hand-edit out of `bench_config.toml`.
    """
    digest = getattr(record, "app_digest", None) if record is not None else None
    if not digest:
        return tag_image
    if docker is not None and docker.image_exists(digest):
        return digest
    # "no longer on this host", never "republished": an image is equally gone when a prune or a
    # hand-run `docker rmi` removed it, and a digest-pinned reference cannot be republished at all.
    message = (
        f"The image {benchname} was running is no longer on this host: {tag_image} resolves to "
        f"different bytes now, or {digest.partition('@')[2]} was removed. Going back on the name "
        "alone would not be the bytes you are going back to."
    )
    if parked:
        return _refuse_parked_rollback(message, digest, benchname)
    raise StaleRollbackDigestError(
        message,
        suggestions=[
            f"The exact bytes, if the registry still has them: fmx switch {benchname} {digest} --pull",
            f"Whatever the tag means now, only if you know it is fixed: fmx switch {benchname} {tag_image} --pull",
        ],
    )


def _refuse_parked_rollback(message: str, digest: str, benchname: str | None) -> str:
    """The same refusal, with the only moves a PARKED bench actually accepts.

    A park rejects an explicit image, so every route here goes through the park's own verbs:
    fetch the exact bytes back first, then the ordinary parked go-back, or accept the new image.
    """
    raise StaleRollbackDigestError(
        message,
        suggestions=[
            f"Fetch those bytes back, then go back: docker pull {digest}, then "
            f"fmx switch {benchname} --previous --restore-db",
            f"Or accept the image it switched to, leaving it live: fmx switch {benchname} --dismiss",
        ],
    )


def _resolve_switch_image(
    state, image: str | None, previous: bool, nginx_image: str | None, docker=None, benchname: str | None = None
) -> tuple[str | None, str | None, str | None]:
    """(target_image, target_nginx_image, error) for ``fm switch``: explicit IMAGE xor ``--previous``.

    A rollback target brings its own companion: the pair that ran together is recorded on the
    deployment, so `--previous` must not send the resolver looking for a label. An image baked
    before `fm.nginx.image` existed has none, and refusing to roll back to a release fm itself
    recorded the companion for would be inventing a problem out of the fix for one.

    ``--previous`` prefers the recorded digest (``repo@sha256:...``) over the tag when ``docker``
    (an optional live daemon handle) can still resolve it: the digest is the exact bytes that
    were running, a tag may since have moved to point at something else entirely. A record with
    no digest (older record, or an image that was never pushed) rolls back on the tag exactly as
    before, silently. A record whose digest no longer resolves raises ``StaleRollbackDigestError``
    instead of quietly falling back: a rollback runs because production is broken, and "whatever
    the tag means now" can hand back the exact image being rolled away from, reported as success.
    """
    if image and previous:
        return None, None, "Pass either an explicit image or --previous, not both."
    if previous:
        prev = state.previous if state and state.previous else None
        if not prev or not prev.app_image:
            return None, None, "No previous image recorded; nothing to roll back to (pass an explicit image)."
        target = _exact_rollback_target(prev, prev.app_image, docker, benchname)
        return target, nginx_image or prev.nginx_image, None
    if not image:
        return None, None, "Missing target: pass an image reference or --previous."
    error = _switch_target_shape_error(image)
    if error:
        return None, None, error
    return image, nginx_image, None


def _reject_impossible_keep(output, keep: int | None) -> None:
    """Refuse ``--keep`` below 1 instead of silently rewriting it.

    ``plan_release_prune`` floors the retention at 1 (the current release is
    never pruned), so ``--keep 0`` used to mean ``--keep 1`` with nothing said:
    an operator asking to drop all history kept a row and its image tag anyway.
    The floor stays as the pure function's backstop; the impossible ask is
    refused here, where the operator can see it.
    """
    if keep is not None and keep < 1:
        output.display_error("--keep must be at least 1: the current release is never pruned.")
        raise typer.Exit(2)


def _parked_restore_db_source(benchname: str, in_progress) -> "tuple[str | None, str | None]":
    """(restore source dir, error) for ``--restore-db`` against a PARKED switch.

    ``restore_db_dir`` names the operator's own requested dump once ANY ``--restore-db`` has
    been attempted anywhere in this park's life -- the right source whenever it is set.
    Otherwise ``restore_db_requested`` says whether that is because none ever was (``False``,
    proven by a fmx new enough to record it the moment this park began: ``backup_dir``, this
    switch's OWN pre-migrate snapshot, is exactly what a --previous/finish now wants) or because
    the record cannot tell (``None``, a park from before this field existed): refuse rather than
    guess ``backup_dir`` is the operator's requested dump -- that silently restores the current
    database onto itself, the bug ``restore_db_dir`` was added to fix.
    """
    if in_progress.restore_db_dir:
        return in_progress.restore_db_dir, None
    if in_progress.restore_db_requested is False:
        if not in_progress.backup_dir:
            return None, (
                f"No DB backup recorded for {benchname}'s unfinished switch; nothing to restore. "
                f"Dumps live under {benchname}/backups/deploy-*/ -- restore manually if one exists."
            )
        return in_progress.backup_dir, None
    return None, (
        f"{benchname}'s unfinished switch asked to restore an older database, but it was "
        "paused by an older fmx that didn't record which backup. Resuming would restore "
        "the wrong one, so fmx won't. Restore the backup you want from "
        f"{benchname}/backups/deploy-*/ by hand, or cancel the switch: "
        f"fmx switch {benchname} --dismiss"
    )


def _find_current_deploy_backups(state) -> "tuple[dict[str, str], str | None]":
    """({site: dump_path}, error) -- the pre-migrate DB dumps recorded for the CURRENT deploy.

    Reads ``current.backups`` directly rather than searching history for a row whose image
    matches: with full ``Deployment`` records, ``current`` already carries them, so there is
    no ambiguity when the same image is deployed twice (a rollback, then forward again) and
    more than one history row would otherwise match.

    Every site, not one: each site has its own schema, so a rollback that restored only
    one would leave the others migrated against code that is being rolled back under them.
    """
    current = state.current if state else None
    if not current:
        return {}, "No current deploy recorded; nothing to restore."
    if not current.backups:
        return {}, (
            f"No DB backup recorded for the current deploy ({current.app_image}). "
            f"Dumps live under <bench>/backups/deploy-*/ -- restore manually if one exists."
        )
    return current.backups, None


def _effective_migrate(bench: Bench, migrate: bool | None) -> bool:
    """Whether this switch will actually run bench migrate: an explicit --migrate/--no-migrate
    wins, otherwise the bench's own [switch].migrate default applies."""
    if migrate is not None:
        return migrate
    switch_config = bench.bench_config.switch or SwitchConfig()
    return switch_config.migrate


def _is_backward_migrate(state, target: str | None, migrate: bool) -> bool:
    """True when ``target`` is the image this bench already migrated away FROM and this switch
    migrates: running IMAGE's older code would sync the schema from ITS definitions, reverting
    type/index changes and deleting doctypes it never knew about. Keyed off the deploy record
    (``previous`` + ``current.migrate_status``), not the ``--previous`` flag itself, so an
    explicit older image and a parked go-back that still migrates are caught the same way."""
    # Matched against the record's digest as well as its tag: `--previous` resolves to
    # `repo@sha256:...` when one was recorded, so a tag-only comparison silently stopped firing
    # on exactly the command this guard was written for -- an older image migrating a newer
    # schema, which deletes doctypes it does not know.
    previous_refs = {
        getattr(state.previous, "app_image", None),
        getattr(state.previous, "app_digest", None),
    } if state and state.previous else set()
    return bool(
        migrate
        and state
        and state.previous
        and state.current
        and target in previous_refs - {None}
        and state.current.migrate_status == "migrated"
    )


def _warn_backward_migrate(output, bench: Bench, state, target: str) -> None:
    """Warn and ask before a backward migrate; declining or no terminal to ask on refuses.

    Asks rather than refuses outright (AGENTS.md flag law): the operator may have good reason
    to act, so the decision is theirs, named by its own flag (--allow-backward-migrate, not
    --yes, which only ever answers --restore-db).
    """
    newer_image = state.current.app_image
    sites = ", ".join(f"{site} (migrated by {newer_image})" for site in bench.bench_config.site_names)
    backups = state.current.backups or {}
    backup_dir = str(Path(next(iter(backups.values()))).parent) if backups else "none recorded"
    output.warning(f"This bench's schema is ahead of {target}.")
    output.print(
        "  A migration with older code does not undo anything. Frappe has no "
        f"direction check: it will sync the schema from {target}'s own definitions, reverting "
        f"type and index changes, and will DELETE doctypes that {target} does not know about",
        emoji_code="",
    )
    blocks.fact(output, "Sites affected", sites)
    blocks.fact(output, "Backups taken before that migration", backup_dir)
    choice = output.prompt_ask(
        prompt="Proceed with the migration? (default: no)",
        choices=["yes", "no"],
        default="no",
        required_flag="--allow-backward-migrate",
    )
    if choice != "yes":
        blocks.aborted(output)
        raise typer.Exit(1)


def _warn_resume_no_migrate(output, benchname: str, in_progress) -> None:
    """Warn when `--no-migrate` resumes a switch already partway through `bench migrate`
    (Operator decision, 7 December 2026): allowed, but any site this park never finished
    migrating ships exactly as half-applied as the interrupted run left it.

    Silent when the park never reached migrate (nothing to leave half-done) or already
    finished every site it touched (no site is still 'started').
    """
    if in_progress.all_sites:
        # A custom [switch].migrate_command runs once for the whole bench: no per-site
        # record, so the sentinel site "*" stands in for all of them (SiteMigration docstring).
        mark = in_progress.sites.get("*")
        if mark is None or mark.status != "started":
            return
        output.warning(
            f"{benchname}'s paused switch was partway through its migrate command; "
            "with --no-migrate, it stays half-migrated."
        )
        return
    partial = sorted(s for s, m in in_progress.sites.items() if m.status == "started")
    if not partial:
        return
    done = sorted(s for s, m in in_progress.sites.items() if m.status == "done")
    partial_join = ", ".join(partial)
    verb = "stays" if len(partial) == 1 else "stay"
    prefix = f"{benchname}'s paused switch "
    if done:
        prefix += f"had migrated {', '.join(done)} and was partway through {partial_join}; "
    else:
        prefix += f"was partway through {partial_join}; "
    output.warning(prefix + f"with --no-migrate, {partial_join} {verb} half-migrated")


def _switch_result(bench: Bench) -> dict:
    """What is running after a successful switch: image, digest, the deploy record's id, the
    sites it migrated, and every service's current state -- read off the bench's own config
    and compose files, never re-inspected.
    """
    deployments = bench.bench_config.deployments
    current = deployments.current if deployments else None
    result: dict = {}
    if current:
        result["image"] = current.app_image
        deploy_id = getattr(current, "deployed_at", None)
        if deploy_id is not None:
            result["deploy_id"] = deploy_id
        digest = ImageRef.parse(current.app_image).digest
        if digest:
            result["digest"] = digest
        result["sites_migrated"] = (
            bench.bench_config.site_names if getattr(current, "migrate_status", None) == "migrated" else []
        )

    services = set(bench.compose_file_manager.get_services_list(exclude_disabled=True))
    if bench.workers.compose_file_manager.exists():
        services |= set(bench.workers.compose_file_manager.get_services_list())
    status = dict(bench.docker_ops.get_services_running_status())
    try:
        containers = bench.workers.compose_file_manager.get_container_names().values()
        all_statuses = bench.workers.docker_client.compose.get_all_services_status()
        status.update({s["Service"]: s["State"] for s in all_statuses if s.get("Name") in containers})
    except DockerException:
        pass
    result["services"] = [{"service": s, "state": status.get(s)} for s in sorted(services)]
    return result


@example(
    "Switch to an image you baked",
    "{benchname} local/mybench:20260721-abc123",
    detail="fmx bake prints the image; fmx info lists the ones this bench has already run.",
    benchname="mybench",
)
@example(
    "Switch to an image from a registry",
    "{benchname} ghcr.io/acme/mybench:v15.2.1",
    detail="Pulled with your ambient docker login when it is not already local.",
    benchname="mybench",
)
@example(
    "Switch without draining",
    "{benchname} local/mybench:20260721-abc123 --no-drain",
    detail="Interrupted; RQ marks the job failed (or retries it) within about 10 minutes.",
    benchname="mybench",
)
@example(
    "Switch with a shorter maintenance window",
    "{benchname} local/mybench:20260721-abc123 --maintenance migrate",
    detail="Drains while the site still serves, then pages only right before the backup.",
    benchname="mybench",
)
@example(
    "Roll back the last deploy",
    "{benchname} --previous",
    benchname="mybench",
)
@example(
    "Roll back code and database together",
    "{benchname} --previous --restore-db",
    detail="For when the migration is the problem: the dump taken before it goes back with the older code.",
    benchname="mybench",
)
@example(
    "Roll back code and database unattended",
    "{benchname} --previous --restore-db --yes",
    detail="Without --yes fmx asks you to type the schema name, and refuses when there is no terminal to ask on.",
    benchname="mybench",
)
@example(
    "Finish a parked switch that must migrate with older code",
    "{benchname} --previous --migrate --allow-backward-migrate",
    detail="fmx warns and asks first either way; this answers that question up front for an unattended run.",
    benchname="mybench",
)
@example(
    "Roll back more than one release",
    "{benchname} local/mybench:20260718-9f21e0 --no-migrate",
    detail="--previous only knows the last image, so name an older one explicitly and keep migrate off.",
    benchname="mybench",
)
@bench_lock(operation="switch")
def switch(
    ctx: typer.Context,
    benchname: RequiredBenchNameArgument,
    image: Annotated[
        str | None,
        typer.Argument(
            help="Image to switch to: an image reference, which is a repository plus a version, such as ghcr.io/acme/mybench:v15.2.1. Omit when using --previous.",
            show_default=False,
        ),
    ] = None,
    nginx_image: Annotated[
        str | None,
        typer.Option(
            "--nginx-image",
            metavar="REPO[:TAG]",
            help="The companion assets image for this deploy. Recorded beside the app image, never worked out from its name. Omitted, fmx reads the 'fm.nginx.image' label the bake stamped on the app image.",
            show_default=False,
        ),
    ] = None,
    previous: Annotated[
        bool,
        typer.Option("--previous", help="Roll back to the previously deployed image, with migrate disabled."),
    ] = False,
    migrate: Annotated[
        bool | None,
        typer.Option(
            "--migrate/--no-migrate",
            help="Force or skip bench migrate for this run, overriding the bench config.",
            show_default=False,
        ),
    ] = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="Wait for in-flight RQ jobs before migrating or swapping, and abort the switch if they outlast \\[workers].drain_timeout; --no-drain suspends new jobs immediately and interrupts the ones already running instead -- before migrate when this switch migrates, otherwise when the swap replaces the containers.",
            show_default=True,
        ),
    ] = True,
    pull: Annotated[
        bool,
        typer.Option(
            "--pull",
            help="Fetch the image even when a copy of that name is already on this host. A republished tag (CI rebuilding ':prod' over itself) keeps its name, so without this the switch deploys the bytes already here and reports success.",
            show_default=False,
        ),
    ] = False,
    maintenance: Annotated[
        Literal["drain", "migrate", "never"] | None,
        typer.Option(
            "--maintenance",
            help="Override \\[switch].maintenance for this run only. 'drain' pages before the drain and swap (today's order); 'migrate' drains while the site still serves, then pages before backup; 'never' never pages, asserting the migration is additive -- fmx cannot check that and says so.",
            show_default=False,
        ),
    ] = None,
    allow_backward_migrate: Annotated[
        bool,
        typer.Option(
            "--allow-backward-migrate",
            help="Accept a migrate that reverts the schema and deletes doctypes the target image does not define, past fmx's warning. A decision about what happens, so it is its own flag, never --yes.",
        ),
    ] = False,
    restore_db: Annotated[
        bool,
        typer.Option(
            "--restore-db",
            help="Also restore the DB dump taken during the deploy you are undoing. This REPLACES the current database: the dump drops and recreates every table, so everything written since that deploy is lost. fmx asks you to confirm before importing.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Accept the --restore-db overwrite without being asked. The only way to restore a dump unattended, and the only thing this flag skips.",
        ),
    ] = False,
    keep: Annotated[
        int | None,
        typer.Option(
            "--keep",
            metavar="N",
            help="After a successful deploy, prune old releases keeping the newest N (minimum 1; see fmx prune).",
            show_default=False,
        ),
    ] = None,
    rolling: Annotated[
        bool | None,
        typer.Option(
            "--rolling/--no-rolling",
            help="Force or disable the rolling web swap; the default is automatic whenever the overlap is safe. Forcing it is only safe when both versions run against the same database schema. A rolling swap drains the old replica before removing it and minimises the request-drop window, it does not close it (about one request per swap under continuous load) -- for zero loss, use --no-rolling with a maintenance window.",
            show_default=False,
        ),
    ] = None,
    dismiss: Annotated[
        bool,
        typer.Option(
            "--dismiss",
            help="Accept a parked (unfinished) switch as final: clears the mark, drops the maintenance page, and resumes job processing. Decides what happens rather than confirming it, so it is its own flag, not --yes; takes no image and no --previous.",
        ),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Switch a bench to an already-built image, or roll back

    A switch is not just an image change. By default it takes a database backup, raises a maintenance page for the schema-changing steps, and runs bench migrate against the new image, so plan for the site to be briefly unavailable. Each of those is a \\[switch] config key and can be turned off there.

    The maintenance window has three shapes, set by \\[switch].maintenance or overridden for this run with --maintenance: 'drain' (default) pages before the drain and swap; 'migrate' drains while the site still serves, then pages before the backup; 'never' never pages, asserting the migration is additive, which fmx cannot check.

    Jobs are drained first: fmx waits for in-flight RQ jobs and lifts the suspend once the switch finishes. --no-drain suspends new jobs immediately instead and interrupts whatever is already running -- before migrate when this switch migrates (SIGINT, force-stop after \\[workers].kill_timeout), otherwise when the containers are replaced in the swap; \\[workers].drain = false keeps today's no-suspend-at-all behaviour.
    """
    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    _reject_impossible_keep(output, keep)
    bench = _load_image_bench(ctx, benchname)

    state = bench.bench_config.deployments
    in_progress = state.in_progress if state else None

    # Lazy: a plain resolution failure (bad target, no --previous history, ...) must never
    # construct the orchestrator -- only the parked-specific branches below need it before the
    # final `.deploy()` call, which is where it was always built.
    orchestrator: DeployOrchestrator | None = None

    def orch() -> DeployOrchestrator:
        nonlocal orchestrator
        if orchestrator is None:
            orchestrator = DeployOrchestrator(bench, output_handler=output)
        return orchestrator

    if dismiss:
        if image is not None or previous:
            output.display_error("--dismiss takes no image and no --previous: it decides on its own what happens.")
            raise typer.Exit(1)
        if in_progress is None:
            output.effect(f"{benchname} has no unfinished switch; nothing to dismiss.", changed=False)
            raise typer.Exit(0)
        orch().dismiss_unfinished_switch()
        raise typer.Exit(0)

    if in_progress is not None and image and image != in_progress.app_image:
        raise DeployError(
            f"{benchname} has an unfinished switch to {in_progress.app_image}. Finish it, go back, or "
            "accept it before deploying anything else.",
            suggestions=orch().unfinished_switch_suggestions(),
        )

    if in_progress is not None and previous and not restore_db:
        # Going back while parked without the DB would run the ORIGIN code against whatever the
        # migrate stopped at, which is exactly the mismatch Parking exists to prevent.
        output.display_error(
            f"{benchname} has an unfinished switch to {in_progress.app_image}; its schema may have moved, "
            f"so going back needs the database too. Run: fmx switch {benchname} --previous --restore-db"
        )
        raise typer.Exit(1)

    if in_progress is not None and previous:
        # The rollback target is what the switch stopped from, not `deployments.previous`: the
        # parked switch never reached `_record`, so `previous` still names an OLDER release.
        target = in_progress.from_image
        target_nginx_image = nginx_image or (state.current.nginx_image if state and state.current else None)
        if target is None:
            output.display_error(f"{benchname}'s unfinished switch recorded no previous image to go back to.")
            raise typer.Exit(1)
        # The reference the operator named, kept for the RECORD while the digest below is what
        # actually runs: pinning rewrote the bench's recorded image to `repo@sha256:...`, so
        # `fmx info` answered with a digest where every reader expects the tag.
        record_as = target
        # `current` is the record of the deploy this switch started FROM, since the parked switch
        # never wrote its own, so its digest pins exactly the bytes `from_image` named. Without
        # this the most critical way back, from a bench parked mid-switch, is the one path still
        # resolving a bare tag. Guarded on the reference matching: a record naming a different
        # image carries a digest for different bytes, and pinning to it would be worse than a tag.
        current = state.current if state else None
        if current is not None and getattr(current, "app_image", None) == target:
            target = _exact_rollback_target(current, target, bench.docker_client, benchname, parked=True)
    else:
        record_as = state.previous.app_image if previous and state and state.previous else None
        target, target_nginx_image, error = _resolve_switch_image(
            state, image, previous, nginx_image, docker=bench.docker_client, benchname=benchname
        )
        if error:
            output.display_error(error)
            raise typer.Exit(1)

    if (
        in_progress is not None
        and not previous
        and nginx_image
        and in_progress.nginx_image
        and nginx_image != in_progress.nginx_image
    ):
        output.warning(
            f"{benchname}'s unfinished switch recorded nginx image {in_progress.nginx_image}; "
            f"resuming with {nginx_image} instead."
        )

    requested_no_migrate = migrate is False

    # Rollback safety default: old code must never migrate a newer schema.
    if previous and migrate is None:
        migrate = False
        output.effect("Rollback: migrate disabled for this run (override with --migrate)", changed=False)

    if in_progress is not None and not previous and requested_no_migrate:
        _warn_resume_no_migrate(output, benchname, in_progress)

    if _is_backward_migrate(state, target, _effective_migrate(bench, migrate)) and not allow_backward_migrate:
        _warn_backward_migrate(output, bench, state, target)

    dumps: dict[str, Path] = {}
    if restore_db:
        if in_progress is not None:
            source_dir, error = _parked_restore_db_source(benchname, in_progress)
            if error:
                output.display_error(error)
                raise typer.Exit(1)
            recorded = orch().backups_from(source_dir)
            missing = [site for site in orch().sites if site not in recorded]
            if missing:
                output.display_error(f"Recorded DB backup(s) missing on disk for: {', '.join(sorted(missing))}")
                raise typer.Exit(1)
            dumps = recorded
        else:
            recorded_paths, error = _find_current_deploy_backups(state)
            if error:
                output.display_error(error)
                raise typer.Exit(1)
            missing = [p for p in recorded_paths.values() if not Path(p).exists()]
            if missing:
                # All or nothing: restoring the sites whose dumps survive would leave the bench
                # split across two points in time, which is harder to reason about than not starting.
                output.display_error(f"Recorded DB backup(s) missing on disk: {', '.join(sorted(missing))}")
                raise typer.Exit(1)
            dumps = {site: Path(p) for site, p in recorded_paths.items()}

    # No local `except DeployError`: it caught the error, printed only `str(e)` and re-raised
    # typer.Exit(1), which swallowed the `suggestions` main.py's handler exists to render -- so a
    # halted deploy named its symptom and not the command that recovers from it. DeployError's
    # exit_code is already 1, so the global handler produces the same status.
    # Every head DeployOrchestrator sets needs a live spinner to render into: without one the
    # whole deploy -- image pulls, per-site migrations, the rolling swap, each of them minutes --
    # drew nothing on a terminal, because change_head refreshes the Live but never starts it.
    with spinner(output, f"Deploying {benchname}"):
        orch().deploy(
            target,
            nginx_image=target_nginx_image,
            rolling=rolling,
            migrate_override=migrate,
            maintenance_override=maintenance,
            restore_db_dumps=dumps,
            prune_keep=keep,
            restore_confirmed=yes,
            drain=drain,
            pull=pull,
            record_as=record_as,
        )
    if output.wants_structured_data:
        output.print_data(_switch_result(bench))


