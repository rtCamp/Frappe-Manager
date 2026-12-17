"""Copy one site's database onto another site, on this bench or another one on the host.

`--db-site` on `fmx reset` and `fmx create` is "this site holds that site's data" rather than
"this site is empty". The use it was written for is a QA site refilled from a template site:
the template is a real site, so every `fmx switch`/`fmx migrate` over its bench migrates it
too and the fixtures never go stale against a new schema.

The source may be a site of another bench because both bench directories are on one host: the
dump is taken inside the SOURCE bench's own frappe container, with the credentials and TLS
material that container already carries, lands on the host, and is imported inside the
target's. Neither container is ever asked about a database that is not its own.

The name says `db` because the database is all that moves. Uploaded files, the site's own
config and its hostname stay the target's.

What this moves, and nothing else:

* the source schema, imported over the target's (the dump opens with DROP TABLE per table);
* ``encryption_key`` from the source's ``site_config.json``.

The key is not optional. Frappe encrypts stored secrets with it, so rows copied from the
source decrypt to garbage under the target's own key -- every saved password, API token and
credential in the copy. Nothing ELSE from the source's site_config comes across: ``db_name``,
``db_password`` and ``host_name`` describe where that site lives, and the source's values
would point the target at the wrong database and the wrong hostname.

Addresses written INSIDE the data -- a URL stored in a webhook row, a link in a
notification -- still read as the source wrote them. fm does not rewrite them: only the app
knows which of its own columns hold an address and which hold a label that merely looks like
one, and a blind sweep over every text column cannot tell those apart. The caller is told,
and rewrites them itself if its data keeps URLs.
"""

from contextlib import nullcontext
from typing import TYPE_CHECKING

from frappe_manager.docker import DockerException
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.output_manager import OutputHandler, blocks, spinner
from frappe_manager.services_manager.database_service_manager import (
    DatabaseServerServiceInfo,
    MariaDBManager,
)
from frappe_manager.services_manager.postgres_service_manager import PostgresManager
from frappe_manager.services_manager.services_exceptions import DatabaseServiceException
from frappe_manager.site_manager.bench_config import DatabaseEngine
from frappe_manager.site_manager.modules.compose_shape import container_transit_path
from frappe_manager.utils.prune import format_size

if TYPE_CHECKING:
    from pathlib import Path

    from frappe_manager.site_manager.site import Bench

# The two concrete managers, not the abstract base: `db_export` is declared on each engine's
# own class, so a variable typed as the base cannot be asked to dump anything.
SiteDBManager = MariaDBManager | PostgresManager


class SiteSeedError(FrappeManagerException):
    """The seed could not run, or could not finish. Carries its own guidance."""


def _db_manager(bench: "Bench", site: str) -> tuple[SiteDBManager, str]:
    """The client for `site`'s own schema, and the schema name.

    Per site rather than per bench: one bench can serve a mariadb site and a postgres site
    side by side. No TLS material is threaded through, because both ends are refused unless
    their schema is on fm's own server -- see `_refuse_external`.
    """
    db_info = DatabaseServerServiceInfo.import_from_bench(
        site_name=site,
        bench_path=bench.path,
        raise_exception=False,
    )
    db_name = db_info.name or bench.bench_config.db_name
    if not db_name:
        raise SiteSeedError(f"Could not resolve the schema name for '{site}' from its site_config.json.")

    if bench.bench_config.get_database(site).type is DatabaseEngine.postgres:
        manager: SiteDBManager = PostgresManager(
            db_info,
            bench.compose_file_manager,
            bench.docker_client,
            run_on_compose_service="frappe",
        )
    else:
        manager = MariaDBManager(
            db_info,
            bench.compose_file_manager,
            bench.docker_client,
            run_on_compose_service="frappe",
        )
    return manager, db_name


def _refuse_external(bench: "Bench", site: str, role: str) -> None:
    """A schema on a server fm does not own is never read from or written to here.

    The target side is the destructive one -- the import drops every table -- and `fmx reset`
    already refuses it for exactly that reason. The source side is refused too: fm would have
    to carry that server's credentials and CA material into a dump it was not asked to take.
    """
    external = bench.external_database_config(site)
    if external is not None:
        raise SiteSeedError(
            f"Refusing to use '{site}' as the {role}: its database '{external.name}' lives on "
            f"'{external.host}', a server fmx does not own."
        )


def resolve_source(bench: "Bench", services, source: str, output: OutputHandler) -> tuple["Bench", str]:
    """The bench and site `--db-site` names.

    A bare name is a site of the bench being acted on; `BENCH/SITE` may name any bench on this
    host, including a different one. Cross-bench works because both bench directories are on one
    host: the dump is taken inside the SOURCE bench's own frappe container, lands on the host,
    and is imported inside the target's.
    """
    from frappe_manager.site_manager.site import Bench

    bench_part, _, site_part = source.partition("/")
    if site_part:
        source_bench = bench if bench_part == bench.name else Bench.get_object(bench_part, services, output_handler=output)
        source_site = site_part
    else:
        source_bench, source_site = bench, source

    known = source_bench.bench_config.site_names
    if source_site not in known:
        serving = ", ".join(f"'{s}'" for s in known) or "no sites"
        raise SiteSeedError(f"Bench '{source_bench.name}' does not serve '{source_site}'. It serves {serving}.")
    return source_bench, source_site


def resolve_source_bench(services, source: str, output: OutputHandler) -> tuple["Bench", str]:
    """`BENCH/SITE` resolved with no target bench to fall back on.

    What `fmx create` uses for a bench that does not exist yet: a bare site name there would
    have to mean "a site of this bench", and this bench has none.
    """
    from frappe_manager.site_manager.site import Bench

    bench_part, _, site_part = source.partition("/")
    source_bench = Bench.get_object(bench_part, services, output_handler=output)
    return resolve_source(source_bench, services, site_part, output)


def source_label(bench: "Bench", source_bench: "Bench", source: str) -> str:
    """How the source is named back to the operator: qualified only when it is another bench.

    A bare site name is ambiguous across benches, and 'tmpl.example.com' on a host running
    four benches does not say which one was read.
    """
    return source if source_bench.name == bench.name else f"{source_bench.name}/{source}"


def seed(
    bench: "Bench",
    source_bench: "Bench",
    source: str,
    target: str,
    *,
    drain: bool,
    output: OutputHandler,
) -> None:
    """`seed_site_from` with the target bench's background jobs held off for the swap.

    The suspend is the difference between this and `bench reinstall`: a job writing to `target`
    while its tables are dropped and reloaded lands half its work in a database that no longer
    holds the rows it read. `rq_suspended` resumes on any exit, signals included. The SOURCE
    bench's workers are left alone -- it is only read from, and a dump of a site still serving
    is the same guarantee `[switch].maintenance = never` already gives.
    """
    from frappe_manager.site_manager.modules.deploy_orchestrator import DeployOrchestrator
    from frappe_manager.site_manager.modules.worker_drain import rq_suspended

    # Before the drain, not inside the load: `seed_site_from` refuses these too, but by then
    # the target's workers have been suspended and the operator has read "Loading X into Y"
    # for something that was never going to happen. Measured on a real external bench.
    _refuse_external(source_bench, source, "source")
    _refuse_external(bench, target, "target")

    orchestrator = DeployOrchestrator(bench, output_handler=output)
    # `[workers].drain` gates the automatic drain restart/stop/update use; a seed is an explicit
    # request to replace a live database, so it drains regardless of that bench's own default.
    orchestrator.workers_config.drain = True

    if drain and not bench.running:
        output.warning(f"'{bench.name}' is not running, so there are no workers to drain.")

    _warn_if_apps_missing(bench, source_bench, output)

    held = rq_suspended(orchestrator, output, action="seed") if drain and bench.running else nullcontext()
    label = source_label(bench, source_bench, source)
    with held, spinner(output, f"Loading {label} into {target}"):
        seed_site_from(bench, source_bench, source, target, output)

    output.effect(f"{target} now holds {label}'s data; addresses inside it still read {source}")


def _warn_if_apps_missing(bench: "Bench", source_bench: "Bench", output: OutputHandler) -> None:
    """An app the source bench has and the target does not is fatal LATER, inside the first
    bench migrate, as a bare `ModuleNotFoundError` under forty lines of traceback. Measured by
    the --db-file path restoring an erpnext dump into a frappe-only bench. A warning, never a
    refusal: the comparison is bench-level while the data is per site, so a source bench
    carrying an app the SITE never installed would otherwise block a load that works.
    """
    if source_bench.name == bench.name:
        return
    wanted = {app.name for app in (source_bench.bench_config.apps_list or [])}
    present = {app.name for app in (bench.bench_config.apps_list or [])} | {"frappe"}
    missing = sorted(wanted - present)
    if missing:
        output.warning(
            f"'{source_bench.name}' carries {', '.join(missing)} and '{bench.name}' does not, so a "
            f"migrate will fail on the first doctype those apps own. Add them with 'fmx apps add "
            f"{bench.name} {' '.join(missing)}'."
        )


def seed_site_from(
    bench: "Bench",
    source_bench: "Bench",
    source: str,
    target: str,
    output: OutputHandler,
) -> None:
    """Replace `target`'s database with a copy of `source`'s, then carry the encryption key.

    Raises `SiteSeedError` before touching anything when either end is unusable. Once the
    import starts, a failure leaves the target's schema half-written: there is no undo, which
    is what the caller's confirmation is for.
    """
    if source_bench.name == bench.name and source == target:
        raise SiteSeedError(f"--db-site names '{source}', which is the site being acted on. Name a different site.")

    if not source_bench.running:
        raise SiteSeedError(
            f"Bench '{source_bench.name}' is not running, and its frappe container is how its database is "
            f"reached. Start it with 'fmx start {source_bench.name}', then run this again."
        )

    _refuse_external(source_bench, source, "source")
    _refuse_external(bench, target, "target")

    source_manager, source_db = _db_manager(source_bench, source)
    target_manager, target_db = _db_manager(bench, target)

    if source_db == target_db:
        # One schema under two names: the dump and the import would be the same database, so
        # this would destroy the only copy of it for no gain.
        raise SiteSeedError(
            f"'{source}' and '{target}' both record the schema '{source_db}', so there is nothing to copy."
        )

    # Written under the SOURCE bench, because that is the container taking the dump, and keyed by
    # target so two seeds from one template do not race through a single path.
    container_path, rel = container_transit_path(f"seed-db-{target}.sql")
    host_path: Path = source_bench.path / "workspace" / rel

    output.change_head(f"Dumping {source}")
    try:
        source_manager.db_export(source_db, container_path)
    except (DockerException, DatabaseServiceException) as e:
        raise SiteSeedError(f"Could not dump '{source}' ({source_db}): {e}") from e

    if not host_path.exists():
        raise SiteSeedError(
            f"The dump of '{source}' did not reach the host at {host_path}. The export ran, so the "
            f"frappe container of '{source_bench.name}' is not sharing {rel.parent}."
        )

    try:
        blocks.fact(output, f"Dumped {source}", format_size(host_path.stat().st_size))

        output.change_head(f"Dropping and reloading {target}")
        try:
            target_manager.db_import(target_db, host_path, force=True)
        except (DockerException, DatabaseServiceException) as e:
            raise SiteSeedError(
                f"Importing '{source}' into '{target}' ({target_db}) failed: {e}. "
                f"'{target}' is now part-written and has to be reset or seeded again."
            ) from e
    finally:
        # Left behind it is a full copy of the source database sitting in a bench workspace,
        # readable by anything that can read that directory.
        host_path.unlink(missing_ok=True)

    _copy_encryption_key(source_bench, source, bench, target, output)
    _clear_cache(bench, target, output)


def _copy_encryption_key(
    source_bench: "Bench",
    source: str,
    bench: "Bench",
    target: str,
    output: OutputHandler,
) -> None:
    """Carry `source`'s `encryption_key` into `target`'s site_config.json, and nothing else.

    A source with no key recorded is a warning rather than a failure: the import already
    landed, and refusing here would leave the target holding data it cannot read with no
    statement of what happened.
    """
    key = source_bench.get_bench_site_config(source).get("encryption_key")
    if not key:
        output.warning(
            f"'{source}' records no encryption_key, so none was copied. Every encrypted value in "
            f"'{target}' now decrypts to nothing -- saved passwords, API keys and tokens included."
        )
        return
    bench.set_bench_site_config(target, {"encryption_key": key})
    blocks.fact(output, "Copied encryption key", f"from {source}")


def _clear_cache(bench: "Bench", target: str, output: OutputHandler) -> None:
    """Flush redis for the seeded site.

    Frappe caches doctype meta and website routes per schema, so the target's cache still
    describes the data that was just dropped. Best effort: the copy is already in place, and
    a cache that outlives it is a stale page, not a lost database.
    """
    command = " ".join([*bench.app_manager.bench_cli_cmd, "--site", target, "clear-cache"])
    try:
        # The one in-container runner there is; `bench_orchestrator` clears the route cache
        # through the same call for the same reason.
        bench.app_manager._container_run(command)  # noqa: SLF001
    except Exception as e:
        output.warning(
            f"Could not clear the cache for '{target}' ({e}). It may serve the old site's pages until you run: "
            f"fmx shell {bench.name} -c 'bench --site {target} clear-cache'"
        )
