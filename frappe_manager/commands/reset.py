from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands import check_bench_migration_required
from frappe_manager.commands.arguments import BenchSiteArgument
from frappe_manager.output_manager import blocks, get_global_output_handler, spinner
from frappe_manager.site_manager.modules.site_seed import SiteSeedError, resolve_source, seed, source_label
from frappe_manager.site_manager.site import Bench
from frappe_manager.utils.process_lock import bench_lock


@example(
    "Reset a site to a fresh install",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Reset one named site of a bench that serves several",
    "{benchname}/shop.example.com",
    detail="Only that site is reinstalled. The bench and its other sites keep running and keep their data.",
    benchname="mybench",
)
@example(
    "Reset and set a new administrator password",
    "{benchname} --admin-pass 'new-password'",
    benchname="mybench",
)
@example(
    "Reset unattended",
    "{benchname} --yes",
    detail="Skips the confirmation. Nothing else about the reset changes.",
    benchname="mybench",
)
@example(
    "Refill a site from a template site kept beside it",
    "{benchname}/qa.example.com --db-site tmpl.example.com",
    detail="qa gets a copy of tmpl's database and tmpl's encryption key. Addresses stored inside the data still read tmpl.",
    benchname="mybench",
)
@example(
    "Refill a site from a site of another bench on this host",
    "{benchname}/qa.example.com --db-site templates/golden.example.com",
    detail="The dump is taken inside the templates bench's own container; that bench has to be running.",
    benchname="mybench",
)
@bench_lock(param="address", operation="reset")
def reset(
    ctx: typer.Context,
    address: BenchSiteArgument = None,
    db_site: Annotated[
        str | None,
        typer.Option(
            "--db-site",
            metavar="(BENCH/)SITE",
            help="Load another site's database over this one instead of reinstalling it empty, with that site's encryption key so the copied secrets stay readable. A bare name is a site of this bench; BENCH/SITE may name another bench on this host, which has to be running. Only the database moves: files, site config and hostname stay this site's. --admin-pass has nothing to apply to and is refused with it.",
            show_default=False,
        ),
    ] = None,
    drain: Annotated[
        bool,
        typer.Option(
            "--drain/--no-drain",
            help="With --db-site: wait for in-flight background jobs before replacing the database. --no-drain replaces it while they run, which can corrupt a job mid-write.",
        ),
    ] = True,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Reset without the confirmation. The site data is gone either way."),
    ] = False,
    admin_pass: Annotated[
        str | None,
        typer.Option(
            help="Administrator password for the reinstalled site. Taken from site_config.json, then common_site_config.json, or prompted for, when omitted."
        ),
    ] = None,
):
    """
    Destroy one site: drop its database and reinstall every app, losing all site data

    The address picks the site. fmx reset BENCH resets the bench's own site; fmx reset BENCH/SITE resets exactly SITE and leaves the bench's other sites alone.

    --db-site loads another site's database over this one rather than reinstalling it empty, and copies that site's encryption_key into this site's site_config.json so the copied rows stay decryptable. The source may be a site of this bench, or BENCH/SITE on another bench of this host; that bench has to be running, because its own frappe container is how its database is reached. Only the database moves -- files, site config and hostname stay this site's -- and addresses stored INSIDE the data still read as the source wrote them, so rewrite those yourself if your data keeps URLs.

    Only a site whose database is on the server fmx owns can be reset or seeded. A site with its own \\[database] entry is refused, because that schema is not fmx's to drop.
    """

    check_bench_migration_required(address)

    services_manager = ctx.obj["services"]

    output = get_global_output_handler()
    bench = Bench.get_object(address, services_manager, output_handler=output)

    # `site` (not the bench name) is what fm warns about, asks about and refuses over below,
    # matching what it actually reinstalls: on a bench serving several sites, using the bench name
    # here would misname which schema is about to be dropped.
    named_site = ctx.obj.get("site") if ctx.obj else None
    site = named_site or bench.site_name

    # Checked ahead of the confirmation: asking a question fm can't honour wastes the operator's
    # consent. `external_database_config` is keyed on the SITE being reset, not the bench, so a
    # bench holding one mariadb site and one external site resets the first and refuses the
    # second -- the same switch `fm delete` uses to decline dropping a schema it doesn't own.
    external_db = bench.external_database_config(site)
    if external_db is not None:
        output.display_error(
            f"Refusing to reset '{site}': its database '{external_db.name}' lives on '{external_db.host}', a server fmx does not own. `bench reinstall` drops and recreates the schema, and that schema is not fmx's to drop.",
        )
        raise typer.Exit(1)

    source: tuple[Bench, str] | None = None
    if db_site is not None:
        if admin_pass is not None:
            output.display_error(
                "--admin-pass has nothing to apply to with --db-site: the site's users arrive in the copied "
                "database, so its administrator password is the source site's."
            )
            raise typer.Exit(2)
        # Resolved and validated BEFORE the confirmation, for the same reason the external-db
        # check above is: a question fm cannot honour wastes the operator's consent.
        try:
            source = resolve_source(bench, services_manager, db_site, output)
        except SiteSeedError as e:
            output.display_error(str(e))
            raise typer.Exit(2) from e
        if source[0].name == bench.name and source[1] == site:
            output.display_error(f"--db-site names '{site}', which is the site being reset. Name a different site.")
            raise typer.Exit(2)

    if not yes:
        # The bench is loaded first, so a mistyped name fails as "not found"
        # rather than offering to destroy whatever it did resolve to. Without a
        # TTY prompt_ask raises NonInteractiveError naming --yes: refusing is the
        # only safe answer when nobody is there to read the question.
        if source:
            label = source_label(bench, *source)
            output.warning(
                f"Loading '{label}'s database into '{site}' drops every table in '{site}' and reloads them "
                f"from '{label}'. Everything '{site}' holds now is lost, and there is no undo.",
            )
            verb = f"load [bold][fm.ok]'{label}'[/bold][/fm.ok] into [bold][fm.ok]'{site}'[/bold][/fm.ok]"
        else:
            output.warning(
                f"Resetting '{site}' drops its database and reinstalls every app. Every site record, file and customisation is lost, and there is no undo.",
            )
            verb = f"reset [bold][fm.ok]'{site}'[/bold][/fm.ok]"
        choice = output.prompt_ask(
            prompt=f"🤔 Do you want to {verb}",
            choices=["yes", "no"],
            default="no",
            required_flag="--yes or -y",
        )
        if choice != "yes":
            blocks.aborted(output, "the site is untouched")
            raise typer.Exit(1)

    if source:
        try:
            seed(bench, source[0], source[1], site, drain=drain, output=output)
        except SiteSeedError as e:
            output.display_error(str(e))
            raise typer.Exit(1) from e
        return

    with spinner(output, f"Resetting {site}"):
        bench.reset(admin_pass, site=site)
