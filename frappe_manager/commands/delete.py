import contextlib
import json
from pathlib import Path
from typing import Annotated

import tomlkit
import typer
from typer_examples import example

from frappe_manager import CLI_BENCHES_DIRECTORY
from frappe_manager.commands.arguments import BenchSiteArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.exceptions import MissingArgumentError
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.bench_service import BenchService
from frappe_manager.site_manager.site import Bench, SiteSchema
from frappe_manager.utils.process_lock import bench_lock


def _plural(count: int, noun: str) -> str:
    """`1 site` / `2 sites`. The counts are read out loud in a blast radius, so they must agree."""
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _baked_images(bench: Bench) -> list[str]:
    """The images `fmx bake` built from THIS bench, minus any another bench still needs.

    Asked of the daemon by label, not reconstructed from names and not kept in a config key.
    `fm.baked` marks an image as fm's and `fm.bench` says whose; the companion comes from the
    pair recorded on the artifact itself (`fm.nginx.image`), because bake's own rule is that a
    name rebuilt from another image's name is a guess about somebody else's artifact. A label
    also survives what a config cannot: an edited bench_config, and a bake on another machine.

    A mount bench is the case that matters. `[deployments]` is written by `fmx switch`, which
    refuses a mount bench, so a baked mount bench has no record at all and its images were
    unreachable by any fmx command the moment the bench was deleted.

    Other benches are read raw rather than through `BenchConfig`: one unparseable config must not
    take a delete down, and -- the direction that matters -- an unreadable neighbour must never
    shrink the in-use set, so anything unreadable keeps every image rather than risking one.
    """
    docker = bench.docker_client
    mine: list[str] = []
    for row in docker.images(label=f"fm.bench={bench.name}"):
        tag = row.get("Tag") or ""
        if not tag or tag == "<none>":
            continue
        reference = f"{row.get('Repository', '')}:{tag}"
        if reference not in mine:
            mine.append(reference)
    if not mine:
        return []

    # The companion is read off the app image's own label rather than rebuilt from its name:
    # `default_nginx_image` is bake CHOOSING a name for something it is about to create, and
    # applying that rule to an existing artifact is a guess about somebody else's.
    for image in list(mine):
        companion = docker.image_labels(image).get("fm.nginx.image")
        if companion and companion not in mine:
            mine.append(companion)

    in_use: set[str] = set()
    for other in sorted(CLI_BENCHES_DIRECTORY.iterdir()):
        config = other / "bench_config.toml"
        if other.name == bench.name or not config.is_file():
            continue
        try:
            parsed = tomlkit.parse(config.read_text())
        except Exception as e:
            get_global_output_handler().warning(f"Could not read {other.name}'s config, so no image is removed: {e}")
            return []
        deployed = parsed.get("deployments") or {}
        for key in ("current", "previous"):
            entry = deployed.get(key) or {}
            for image in (entry.get("app_image"), entry.get("nginx_image")):
                if image:
                    in_use.add(str(image))
        # `[deploy_state]` is `[deployments]`'s pre-1.0.0 shape (flat `current_image`/
        # `previous_image`, reshaped into records only by `fmx migrate`'s
        # `_reshape_deploy_state_to_deployments`). An unmigrated or rolled-back sibling still
        # carries only this table, so `deployed` alone sees no current/previous for it and
        # protects none of its images -- if that sibling is stopped, the image it needs to start
        # again gets removed here as "unused".
        legacy_state = parsed.get("deploy_state") or {}
        for key in ("current_image", "previous_image"):
            if legacy_state.get(key):
                in_use.add(str(legacy_state[key]))
        # The same set `prune_releases` protects: a bench seeded from an image, or built on a
        # pinned base, still needs it even though nothing deployed it.
        for key in ("apps_from", "base_image"):
            if parsed.get(key):
                in_use.add(str(parsed[key]))
    return [image for image in mine if image not in in_use]


def _blast_radius(schemas, delete_fm_managed_db: bool | None = True, *, certificates: list | None = None) -> list[tuple[str, str]]:
    """The scope rows shown before a bench serving several sites is destroyed: `(label, value)`
    pairs fed straight into a `Plan` section's `fact()` by the card, one shared source instead
    of a second copy that could say something different (B139).

    Built from `Bench.site_schemas()`, which enumerates `[sites]` -- falling back to every site
    directory still on disk when that table is empty, which is what an unmigrated or rolled-back
    bench looks like -- and reads each site's ACTUAL schema name off its own
    `sites/<site>/site_config.json`, never a name `[sites]` itself might carry: fm only ever
    writes a managed schema's name into the site's own file. Without the fallback this plan read
    "0 sites" for exactly the bench a delete is most likely to be cleaning up, and
    `--delete-fm-managed-db` dropped nothing while reporting success.

    `SiteSchema.droppable` and `SiteSchema.unreadable` partition the sites exactly, so every site
    is reported once. A droppable schema is on the server fm owns for its engine. An unreadable one
    is neither dropped nor deliberately left: fm cannot drop a name it does not know and cannot
    promise it is gone, and that is the case that orphans a schema, so it is reported as itself.
    Everything else has a schema on a server fm does not own, which is named and left alone.

    `droppable` says fm MAY drop it; `delete_fm_managed_db` says whether it will. Reading only the
    first made the plan promise "1 schema dropped" for a run that had not been told to drop
    anything, and which then stopped to ask -- or, non-interactively, refused after the containers
    were already gone.

    `certificates` is the same recovery for TLS: non-empty only when `[ssl].certificates` was
    empty and the raw file still named some (see `Bench._legacy_ssl_certificates`), so the common,
    already-migrated case still folds its certificates into the generic line below instead of
    growing a redundant row.
    """
    rows: list[tuple[str, str]] = [(_plural(len(schemas), "site"), ", ".join(s.site for s in schemas))]

    fm_owned = [s for s in schemas if s.droppable]
    if fm_owned:
        engines = {s.engine.value for s in fm_owned}
        if len(engines) == 1:
            label = f"{', '.join(s.schema for s in fm_owned)}  ({engines.pop()})"
        else:
            # A bench spanning both engines: a single trailing label would misattribute a schema
            # to the wrong server, so each schema names its own.
            label = ", ".join(f"{s.schema} ({s.engine.value})" for s in fm_owned)
        if delete_fm_managed_db is True:
            rows.append((f"{_plural(len(fm_owned), 'schema')} dropped", label))
        elif delete_fm_managed_db is False:
            rows.append((f"{_plural(len(fm_owned), 'schema')} kept", f"{label}  (fmx's own, --delete-fm-managed-db drops)"))
        else:
            rows.append((f"{_plural(len(fm_owned), 'schema')} undecided", f"{label}  (you will be asked)"))

    # `schema` is None for a site whose config records an external host but no database name --
    # what a create that failed in preflight leaves behind. Interpolating it printed the literal
    # "1 schema kept None on 172.17.0.1".
    kept = [
        f"{s.schema or 'no schema recorded'} on {s.external_host}"
        for s in schemas
        if not s.droppable and not s.unreadable
    ]
    if kept:
        rows.append((f"{_plural(len(kept), 'schema')} kept", f"{', '.join(kept)}  (external, not fmx's)"))

    unreadable = [s.site for s in schemas if s.unreadable]
    if unreadable:
        rows.append(
            (
                f"{_plural(len(unreadable), 'schema')} unreadable",
                f"{', '.join(unreadable)}  (no readable site_config.json, a schema may be left behind)",
            )
        )

    rows.append(("", "containers, workspace, certificates"))

    if certificates:
        rows.insert(
            -1,
            (
                f"{_plural(len(certificates), 'certificate')} dropped",
                f"{', '.join(sorted(c.domain for c in certificates))}  (recovered from bench_config.toml's "
                "pre-1.0.0 top-level ssl_certificates)",
            ),
        )
    return rows


def _schema_scope_text(row: dict) -> str:
    """One site's schema fate as a card line, built from the exact `_database_rows` row the
    `--json` document carries under `database` -- the same wording `_blast_radius` uses for the
    bench-wide card, so a schema's fate never reads differently between the two (B139)."""
    if "engine" in row:
        if "dropped" not in row:
            return f"{row['schema']}  ({row['engine']})  undecided  (you will be asked)"
        if row["dropped"]:
            return f"{row['schema']}  ({row['engine']})  dropped"
        return f"{row['schema']}  ({row['engine']})  kept  (fmx's own, --delete-fm-managed-db drops)"
    if row.get("external_host") is not None:
        return f"{row['schema'] or 'no schema recorded'} on {row['external_host']}  (external, not fmx's)"
    return "no readable site_config.json, a schema may be left behind"


def _print_deletion_plan(
    output, benchname: str, schemas, delete_fm_managed_db: bool | None = True, *, certificates: list | None = None
) -> int:
    """The plan shown before any whole-bench deletion (and by --dry-run): what dies, where it
    lives and how big it is. Rendered through `output_manager/plan.py` so the card and
    `--dry-run --json`'s document are built from the same rows instead of two independent
    listings that can drift apart (B139) -- the json document is assembled by the caller from
    the `dir_bytes` this returns and from `_blast_radius`/`_database_rows` directly.

    The card itself is skipped under `--json`: `Plan.render()` is a `ConsoleRenderable` and
    `print_data` puts a `ConsoleRenderable` on stdout, which would otherwise sit ahead of the
    JSON document on the one stream a script reads.
    """
    from frappe_manager.output_manager.plan import Plan
    from frappe_manager.utils.prune import dir_size, format_size

    output.warning(f"This will permanently delete bench '{benchname}':")
    bench_dir = CLI_BENCHES_DIRECTORY / benchname
    dir_bytes = dir_size(bench_dir) if bench_dir.exists() else 0

    if not output.wants_structured_data:
        plan = Plan(benchname)
        scope = plan.section("scope")
        if bench_dir.exists():
            scope.fact("dir", f"{bench_dir}  ({format_size(dir_bytes)})")
        for label, value in _blast_radius(schemas, delete_fm_managed_db, certificates=certificates):
            scope.fact(label, value)
        output.print_data(plan.render())

    return dir_bytes


def _print_site_deletion_plan(
    output, benchname: str, site: str, database_row: dict | None, backup_paths: list[str], delete_backups: bool
) -> None:
    """The site-scoped twin of `_print_deletion_plan`: the schema's fate and the backup paths
    `--dry-run --json` already carries (B139), now on the card a human reads too. Built from
    `database_row`/`backup_paths`, the exact values the caller's `--json` rows are built from,
    so the card and the document can never show the schema or the backups differently.
    """
    if output.wants_structured_data:
        return

    from frappe_manager.output_manager.plan import Plan

    plan = Plan(f"{benchname}/{site}")
    scope = plan.section("scope")
    if database_row is not None:
        scope.fact("schema", _schema_scope_text(database_row))
    if backup_paths:
        kept, deleted = ([], backup_paths) if delete_backups else (backup_paths, [])
        if deleted:
            scope.fact(f"{_plural(len(deleted), 'backup')} deleted", ", ".join(deleted))
        if kept:
            scope.fact(f"{_plural(len(kept), 'backup')} kept", ", ".join(kept))
    output.print_data(plan.render())


def _confirm_bench_name(output, benchname: str) -> None:
    """Require the bench name typed back; anything else (including a bare Enter) removes
    nothing. The ceremony for EVERY whole-bench deletion: delete is the one command that
    destroys user data with no undo, and the typed name catches the wrong-bench /
    wrong-terminal accident a y/N cannot. The plan was printed just above by
    `_print_deletion_plan`."""
    typed = output.prompt_ask(
        prompt="Type the bench name to confirm deletion (anything else aborts)", required_flag="--yes or -y"
    )

    if typed.strip() != benchname:
        # The typed value is deliberately not echoed: it goes through rich markup, where a stray
        # bracket in a typo would render as nothing and make the refusal look like it lost the input.
        output.print("Cancelled: that is not the bench name. Nothing was removed.", emoji_code=":x:")
        raise typer.Exit(1)


def _resolve_bench_or_cleanup(bench_service: BenchService, benchname: str) -> Bench | None:
    """The bench a plan or a removal acts on, or None when even a cleanup stand-in cannot be built.

    Falls back to `_create_cleanup_bench` -- a synthetic config with no recorded `[sites]` or
    `[ssl]`, whose `.path` still names the real bench directory -- on ANY failure to load the real
    one, not only a missing file: `BenchService.delete_bench` already does this for
    `FileNotFoundError` because an unloadable config is the cleanup case delete exists to serve,
    and it has to stay deletable. Widened to every failure here (and there) because a config that
    EXISTS but will not parse was never caught at all -- it crashed the whole command instead of
    reaching that fallback, for the bench most in need of being deletable.
    """
    try:
        return bench_service.get_bench(benchname, start_workers_if_stopped=False, start_admin_tools_if_stopped=False)
    except Exception:
        try:
            return bench_service._create_cleanup_bench(benchname)  # noqa: SLF001 -- same fallback `delete_bench` itself uses
        except Exception:
            return None


def _site_schemas(bench_service: BenchService, benchname: str) -> list:
    bench = _resolve_bench_or_cleanup(bench_service, benchname)
    return bench.site_schemas() if bench else []


def _recovered_certificates(bench_service: BenchService, benchname: str) -> list:
    """Certificates `remove_certificate` will drop that `[ssl].certificates` itself cannot name.

    Empty for the overwhelming common case, where `bench_config.toml` already carries them and
    the plan's generic 'containers, workspace, certificates' line is enough. Non-empty only for an
    unmigrated or rolled-back bench -- see `Bench._legacy_ssl_certificates` -- where showing
    nothing here would read as nothing being kept, the same "0 sites" misreading `_blast_radius`
    exists to avoid for schemas.
    """
    bench = _resolve_bench_or_cleanup(bench_service, benchname)
    return bench._legacy_ssl_certificates() if bench else []  # noqa: SLF001 -- the recovery method this plan previews


def _database_rows(schemas, delete_fm_managed_db: bool | None) -> list[dict]:
    """One row per site naming its schema's actual fate, for the `--json` result.

    Success reaching this point means every droppable schema matched `delete_fm_managed_db`
    exactly -- a mismatch raises `orphaned_database_error` first -- and an external schema is
    never dropped regardless of the flag, so both are knowable here without re-asking anything.
    `delete_fm_managed_db is None` means each schema was asked about individually
    (`_resolve_site_schema`), so its own outcome is not tracked back up to this layer: the key is
    omitted rather than guessed. An absent site config has no schema to report at all.
    """
    rows: list[dict] = []
    for s in schemas:
        if s.absent:
            continue
        row: dict = {"site": s.site, "schema": s.schema}
        if s.droppable:
            row["engine"] = s.engine.value
            if delete_fm_managed_db is not None:
                row["dropped"] = delete_fm_managed_db
        else:
            row["external_host"] = s.external_host
            row["dropped"] = False
        rows.append(row)
    return rows


def _single_site_schema(bench: Bench, site: str) -> SiteSchema:
    """The `SiteSchema` for just `site`, read off its own `site_config.json`.

    Deliberately not `bench.site_schemas()`, which enumerates every site the bench serves: the
    `BENCH/SITE` address names exactly one site, and reading the rest to report on this one would
    reintroduce the enumeration this path exists to skip.
    """
    config = bench.sites_dir / site / "site_config.json"
    schema: str | None = None
    with contextlib.suppress(OSError, ValueError):
        schema = json.loads(config.read_text()).get("db_name") or None

    external = bench.bench_config.get_database_config(site)
    return SiteSchema(
        site=site,
        schema=schema,
        external_host=external.host if external else None,
        engine=bench.bench_config.get_database(site).type,
        absent=not config.is_file(),
    )


def _site_backup_paths(bench_config, site: str) -> list[str]:
    """Every backup path `site` had recorded, across current/previous/history, before its removal.

    Captured before `remove_site` pops the site's own entries out of the deploy-history `backups`
    maps, so the paths can be checked against the filesystem afterwards to say which were actually
    deleted and which were kept -- the ground truth `--delete-backups` decides between, rather than
    re-deriving which dumps `_forget_site_backups` considered unreferenced.
    """
    state = bench_config.deployments
    if state is None:
        return []
    records = [r for r in (state.current, state.previous, *state.history) if r is not None]
    return list(dict.fromkeys(row.backups[site] for row in records if site in row.backups))


@example(
    "Delete a bench and its database",
    "{benchname} --delete-fm-managed-db",
    benchname="mybench",
)
@example(
    "Delete one site out of a bench",
    "{benchname}/a.example.com",
    detail="Only that site is removed. The bench and its other sites keep running, so no --all-sites is needed: the address already names exactly one site.",
    benchname="mybench",
)
@example(
    "Delete a bench that serves several sites",
    "{benchname} --all-sites",
    detail="fmx lists every site it is about to destroy, then asks for the bench name typed back.",
    benchname="mybench",
)
@example(
    "Delete the bench but keep the database",
    "{benchname} --no-delete-fm-managed-db",
    detail="The bench is gone; the schema stays on its server.",
    benchname="mybench",
)
@example(
    "Delete unattended",
    "{benchname} --yes --delete-fm-managed-db",
    benchname="mybench",
)
@example(
    "Delete a multi-site bench unattended",
    "{benchname} --all-sites --yes --delete-fm-managed-db",
    detail="--yes skips the confirmation; --all-sites is still required, so no script deletes more than it named.",
    benchname="mybench",
)
@bench_lock(param="address", operation="delete")
def delete(
    ctx: typer.Context,
    address: BenchSiteArgument = None,
    all_sites: Annotated[
        bool,
        typer.Option(
            "--all-sites",
            help="Required to delete a bench that serves more than one site, and it means every one of them. A single-site bench does not need it, and a bench/site address refuses it because that address already names exactly one site.",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Delete without the removal confirmation, including the typed-name confirmation a multi-site bench asks for. The database question is asked anyway, and --all-sites is still required.",
        ),
    ] = False,
    delete_fm_managed_db: Annotated[
        bool | None,
        typer.Option(
            "--delete-fm-managed-db/--no-delete-fm-managed-db",
            help="Drop the schema and user from the database server fmx manages, or keep them. A schema on a server fmx does not own is never dropped, with or without this flag. fmx asks when neither is passed.",
        ),
    ] = None,
    delete_backups: Annotated[
        bool,
        typer.Option(
            "--delete-backups",
            help="Also delete the removed site's recorded database dumps. Off by default: a dump is the last copy of something, and once its history row is gone fmx can no longer offer to prune it, so the paths are printed instead.",
        ),
    ] = False,
    delete_baked_images: Annotated[
        bool,
        typer.Option(
            "--delete-baked-images",
            help="Also remove the app images this bench was built onto with 'fmx bake', and their paired nginx images. Off by default, and it decides what happens rather than confirming it, so --yes never answers it: an image is a build artifact that outlives the bench, and another bench switched onto the same one keeps it. A baked image is several gigabytes, and once the bench is gone no fmx command can find it again.",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Print the deletion plan and exit without deleting anything; never prompts."),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Delete a whole bench, or one site out of one.

    BENCH deletes the bench: every site in it, its containers and volumes, its whole directory, and its TLS certificates. A bench serving more than one site also needs --all-sites and asks for its name typed back, because one word would otherwise destroy several separately named sites.

    BENCH/SITE deletes just that site: its schema, its certificate, its proxy entries and its files. The bench and its other sites keep running.

    The database is decided separately. fmx can drop a site's schema and user from the database server it manages, but a schema on a server fmx does not own is always left in place, --delete-fm-managed-db or not. A schema fmx cannot account for, one whose name is unreadable or whose drop failed, stops the deletion with the bench directory intact, because that directory holds the only record of the schema.
    """

    if not address:
        return

    output = get_global_output_handler()
    if json_result:
        output.set_json_results()
        _apply_fields(fields)

    # The site half of a `BENCH/SITE` address arrives on the context, put there by
    # `bench_site_callback`, so the body keeps receiving a plain bench-directory name.
    site = (ctx.obj or {}).get("site")

    if site and all_sites:
        output.display_error(
            f"--all-sites cannot be combined with the address '{address}/{site}', which already names exactly one site. Drop --all-sites to delete that site, or drop the '/{site}' to delete the whole bench."
        )
        raise typer.Exit(2)

    services_manager = ctx.obj["services"]
    verbose = ctx.obj["verbose"]

    bench_service = BenchService(CLI_BENCHES_DIRECTORY, services_manager, verbose=verbose, output_handler=output)

    if site:
        bench = bench_service.get_bench(address, start_workers_if_stopped=False, start_admin_tools_if_stopped=False)

        # The bench is loaded first, so a name that resolves to nothing fails as "not found"
        # rather than offering to destroy whatever it did find.
        output.warning(
            f"Removing the site '{site}' from bench '{address}' drops its schema when the schema is fmx's to drop, removes its certificate and deletes its files. The bench and its other sites keep running."
        )

        # Captured before any removal: the site's own schema row and its backup paths, read
        # fresh off disk. Feeds the card below, the `--json` result, AND the `--dry-run --json`
        # plan -- one set of facts for all three, so a dry run and the card both report exactly
        # what the real run would act on (B139). Never via `bench.site_schemas()`, which
        # enumerates every site the bench serves -- this address names exactly one, and the
        # result must never say anything about the rest.
        site_entry = _single_site_schema(bench, site)
        backup_paths = _site_backup_paths(bench.bench_config, site)
        database_row = next(iter(_database_rows([site_entry], delete_fm_managed_db)), None)

        _print_site_deletion_plan(output, address, site, database_row, backup_paths, delete_backups)

        if dry_run:
            output.print("Dry run: nothing deleted.", emoji_code="")
            if output.wants_structured_data:
                data: dict = {"kind": "plan", "bench": address, "site": site}
                if database_row is not None:
                    data["database"] = database_row
                if backup_paths:
                    data["backups"] = (
                        {"kept": [], "deleted": backup_paths}
                        if delete_backups
                        else {"kept": backup_paths, "deleted": []}
                    )
                output.print_data(data)
            return
        if not yes:
            choice = output.prompt_ask(
                prompt=f"🤔 Do you want to remove the site [bold][fm.ok]'{site}'[/bold][/fm.ok] from '{address}' (default: no)",
                choices=["yes", "no"],
                default="no",
                required_flag="--yes or -y",
            )
            if choice != "yes":
                output.print("Cancelled.", emoji_code=":x:")
                raise typer.Exit(1)

        bench.remove_site(
            site, delete_fm_managed_db=delete_fm_managed_db, delete_backups=delete_backups
        )
        # The last site on an engine can leave by this path too, not only by deleting the bench.
        bench_service.services.reconcile_database_services()

        if output.wants_structured_data:
            data: dict = {"bench": address, "site": site}
            if database_row is not None:
                data["database"] = database_row
            if backup_paths:
                data["backups"] = {
                    "kept": [p for p in backup_paths if Path(p).exists()],
                    "deleted": [p for p in backup_paths if not Path(p).exists()],
                }
            output.print_data(data)
        return

    schemas = _site_schemas(bench_service, address)
    certificates = _recovered_certificates(bench_service, address)
    plan_bench = _resolve_bench_or_cleanup(bench_service, address) if delete_baked_images else None
    images = _baked_images(plan_bench) if plan_bench else []

    dir_bytes = _print_deletion_plan(output, address, schemas, delete_fm_managed_db, certificates=certificates)
    if images:
        output.print(f"  Images built from this bench ({_plural(len(images), 'image')}):", emoji_code="")
        for image in images:
            output.print(f"image       {image}", emoji_code="", prefix="    ")
    if dry_run:
        output.print("Dry run: nothing deleted.", emoji_code="")
        if output.wants_structured_data:
            bench_dir = CLI_BENCHES_DIRECTORY / address
            data: dict = {
                "kind": "plan",
                "bench": address,
                "dir": str(bench_dir),
                # The card's dir line always shows a size; `--json` carried the path alone,
                # which is the exact drift B139 is about. The byte count comes straight from
                # `_print_deletion_plan`, the same measurement the card above was built from.
                "dir_bytes": dir_bytes,
                "sites": [s.site for s in schemas],
                "database": _database_rows(schemas, delete_fm_managed_db),
                # The card's fixed trailer line, named rather than left for a reader to infer
                # from "dir"/"sites"/"database" alone: those three never mention containers,
                # the workspace, or certificates, and a whole bench deletion takes all three.
                "removes": ["containers", "workspace", "certificates"],
            }
            if delete_baked_images:
                data["images"] = images
            output.print_data(data)
        return

    # Asked here, before a single container is removed. The question used to surface per site
    # inside the removal, so a non-interactive run destroyed the containers and the network and
    # THEN refused, leaving a half-deleted bench to be re-run with the flag. `--yes` deliberately
    # does not answer it: dropping a schema is a decision about what happens, not permission to
    # proceed, and it gets its own flag (docs/commands/index.md).
    if delete_fm_managed_db is None and any(s.droppable for s in schemas) and not output.is_interactive():
        raise MissingArgumentError(
            f"Bench '{address}' has {_plural(len([s for s in schemas if s.droppable]), 'schema')} on a database "
            "server fmx manages, and nothing has said what to do with them.",
            suggestions=["Pass --delete-fm-managed-db to drop them, or --no-delete-fm-managed-db to keep them."],
        )

    if len(schemas) > 1 and not all_sites:
        names = ", ".join(s.site for s in schemas)
        output.display_error(
            f"Bench '{address}' serves {_plural(len(schemas), 'site')}: {names}. Deleting the bench destroys every one of them. Pass --all-sites to say that is what you mean, or delete one site at a time with 'fmx delete {address}/{schemas[0].site}'."
        )
        raise typer.Exit(1)

    confirmed = False
    if not yes:
        _confirm_bench_name(output, address)
        # The name has just been typed. `delete_bench`'s own yes/no would be a second question
        # about the same decision, so it is skipped exactly as --yes skips it.
        confirmed = True

    # Held before the bench goes: the delete takes the directory its docker client is built from.
    # `plan_bench` is already this same bench whenever `images` is non-empty (that list is only
    # ever built from it), so there is nothing left to reload here.
    docker = plan_bench.docker_client if images else None
    bench_service.delete_bench(address, yes=yes or confirmed, delete_fm_managed_db=delete_fm_managed_db)

    removed_images: list[str] = []
    refused_images: list[str] = []
    for image in images:
        # After the bench: its containers hold these, and docker refuses an image in use.
        try:
            docker.rmi(image, stream=False)  # type: ignore[union-attr]  -- images is empty when docker is None
            removed_images.append(image)
        except Exception as e:
            refused_images.append(image)
            get_global_output_handler().info(f"Could not remove {image}: {e}")
    if removed_images:
        output.effect(f"Removed {_plural(len(removed_images), 'image')} built from this bench")
    if refused_images:
        output.warning(
            f"Could not remove {_plural(len(refused_images), 'image')} built from this bench:\n"
            + "\n".join(f"  {image}" for image in refused_images)
            + f"\n  Remove them once nothing holds them: docker rmi {' '.join(refused_images)}"
        )

    if output.wants_structured_data:
        data = {
            "bench": address,
            "dir": str(CLI_BENCHES_DIRECTORY / address),
            "sites": [s.site for s in schemas],
            "database": _database_rows(schemas, delete_fm_managed_db),
        }
        if delete_baked_images:
            data["images"] = [
                {"image": image, "removed": image in removed_images} for image in removed_images + refused_images
            ]
        output.print_data(data)
