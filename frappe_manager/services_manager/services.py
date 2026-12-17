import ipaddress
import os
import platform
import re
import shutil
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import typer
from jinja2 import Template

from frappe_manager import (
    CLI_DIR,
    CLI_SERVICES_DIRECTORY,
    MARIADB_IMAGE,
    MIGRATION_COMMANDS,
    OBSERVE_ONLY_COMMANDS,
    STACK_AUTOSTART_EXEMPT_PREFIXES,
)
from frappe_manager.docker import (
    DOCKER_LINE_NOISE,
    ComposeFile,
    ComposeServiceNotFound,
    DockerClient,
    DockerException,
)
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.services_manager.database_service_manager import (
    DatabaseServerServiceInfo,
    DatabaseServiceManager,
    MariaDBManager,
)
from frappe_manager.services_manager.services_exceptions import (
    DatabaseServicePasswordNotFound,
    ServicesComposeNotExist,
    ServicesException,
    ServicesNotCreated,
)
from frappe_manager.site_manager.modules.realip import (
    PROXY_TRUST_CONF_FILENAME,
    build_proxy_trust_conf,
    trusted_ranges,
)
from frappe_manager.site_manager.modules.transport import pull_failure_cause
from frappe_manager.ssl_manager.nginx_controller import NginxController
from frappe_manager.ssl_manager.proxy_storage import ProxyStoragePaths
from frappe_manager.utils.atomic_write import write_text_atomic
from frappe_manager.utils.datadir_park import read_marker
from frappe_manager.utils.docker import host_run_cp
from frappe_manager.utils.helpers import (
    ImageRef,
    get_template_path,
    get_unix_groups,
    random_password_generate,
)
from frappe_manager.utils.network import (
    compute_network_config,
    detect_running_network,
    find_available_subnet,
    get_docker_network_subnets,
    pick_proxy_ip,
)
from frappe_manager.utils.process_lock import service_lock_scope
from frappe_manager.utils.site import loaded_image_tag, stock_image_present

# fm's own database servers, by compose service name. Each is switched off while no site uses it.
DATABASE_SERVICES = ("mariadb", "postgres")

# The confd/fm.conf bootstrap that pulls fragments into nginx's http context. `global/` and
# `standalone/` are reserved for concerns not yet moved to fragments; written unconditionally now,
# before either directory exists, because nginx accepts a wildcard include of a missing directory
# (measured) -- so a later move is a write plus a delete, not another migration.
FM_DROPINS_CONF_FILENAME = "fm.conf"

# Invariants of the rendered services compose file (templates/docker-compose.services*.tmpl),
# kept here because the rendered file is an artifact an operator reads, not a place to argue in:
#   * mariadb runs with --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci
#     --skip-character-set-client-handshake. Frappe declares the charset per connection and per
#     table, but the server defaults still decide what a dump that omits charset clauses restores
#     as, and the handshake flag stops a client asking for something else.
#   * MARIADB_AUTO_UPGRADE=1 runs mariadb-upgrade when the engine version changes, so a tag bump
#     does not leave the system tables behind.
#   * postgres is pinned to a MAJOR and must stay pinned: there is no equivalent of
#     MARIADB_AUTO_UPGRADE, and a datadir written by one major refuses to start under the next,
#     so a tag bump would stop an install rather than upgrade it (check_postgres_datadir_major
#     below is what catches that). The major tracks the one frappe's own server-test matrix runs
#     postgres against (frappe/frappe .github/workflows/server-tests.yml), not frappe_docker's
#     older pin.
#   * POSTGRES_INITDB_ARGS="--encoding=UTF8 --locale=C": frappe requires UTF8, and a locale taken
#     from the image environment makes index ordering depend on where the container was built,
#     which a dump and restore then silently changes.


def _cause_line(error: Exception) -> str:
    """The one line of a docker failure worth putting in a refusal.

    A DockerException carries the whole invocation and its stderr; the sentence that says WHY is
    usually the last non-empty stderr line ("Pool overlaps with other one on this address space",
    "port is already allocated"). Everything above it is noise the operator cannot act on.
    """
    text = str(error).strip()
    lines = [line.strip().lstrip("'\"") for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        if "Error" in line or "error" in line:
            return line.rstrip("'\"")
    return lines[-1].rstrip("'\"") if lines else error.__class__.__name__


def _port_hint(error: Exception) -> str:
    """Name the way out of a port clash, the one create failure with a setting behind it.

    Worth special-casing because the daemon's own sentence ("Bind for 0.0.0.0:80 failed: port is
    already allocated") names no fix, and that fix is a command which must run BEFORE the install
    it unblocks -- not something an operator finds by retrying.
    """
    text = str(error).lower()
    if "port is already allocated" in text or "address already in use" in text:
        return "\nRun 'fmx services ports --http <port> --https <port>' to publish fmx elsewhere, then retry."
    return ""


_NAME_CONFLICT_RE = re.compile(r'container name "/?([^"]+)" is already in use')


def _conflicting_container_name(error: Exception) -> str | None:
    """The container docker says already owns the name a `compose up` just asked for, parsed out
    of its own refusal ('Conflict. The container name "/fm_mariadb" is already in use by
    container "<id>" ...'), or ``None`` when this failure is something else entirely.
    """
    match = _NAME_CONFLICT_RE.search(str(error))
    return match.group(1) if match else None


class ServicesManager:
    def __init__(
        self,
        path=CLI_SERVICES_DIRECTORY,
        verbose: bool = False,
        invoked_subcommand: str | None = None,
        output_handler: OutputHandler | None = None,
    ) -> None:
        self.path = path
        self.compose_path = self.path / "docker-compose.yml"
        self.invoked_subcommand = invoked_subcommand
        self.output = output_handler or get_global_output_handler()

    def engines_in_use(self) -> set[str]:
        """Which of fm's OWN database servers some site on this host lives on.

        The switch is per SITE and explicit: `[sites."<site>".database]` records which engine and
        whose server (`bench_config.py:1397`), so the host-wide answer is a set read off disk,
        without starting anything.

        Deliberately pessimistic. Every uncertainty answers "mariadb", because that is the engine
        every bench predating this had:

        - a bench whose config cannot be read or parsed. It may hold a site on fm's mariadb, and
          stopping the server under a live site is far worse than running one nobody uses;
        - a bench that records no sites at all, which is what an unmigrated (pre-`[sites]`) config
          looks like from here.

        Answering on what is RECORDED rather than on what is running is the whole point: a stopped
        bench still owns its schema, and a server disabled because nothing happened to be up is a
        bench that cannot start again.
        """
        from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_BENCHES_DIRECTORY
        from frappe_manager.site_manager.bench_config import BenchConfig, DatabaseEngine

        engines: set[str] = set()
        if not CLI_BENCHES_DIRECTORY.is_dir():
            return engines

        for bench_dir in CLI_BENCHES_DIRECTORY.iterdir():
            if not (bench_dir / "docker-compose.yml").is_file():
                continue
            config_path = bench_dir / CLI_BENCH_CONFIG_FILE_NAME
            try:
                config = BenchConfig.import_from_toml(config_path)
            except Exception:
                engines.add(DatabaseEngine.mariadb.value)
                continue
            sites = config.sites or {}
            if not sites:
                engines.add(DatabaseEngine.mariadb.value)
                continue
            engines.update(
                site.database.type.value for site in sites.values() if not site.database.external
            )
        return engines

    def reconcile_database_services(self, engines: set[str] | None = None) -> None:
        """Put each of fm's database services in or out of the `disabled` compose profile, to match
        whether any site on this host actually lives on it, and start or remove its container.

        A host whose every site is on an external database ran a MariaDB nobody connected to: a
        server, its datadir and its memory, maintained for nothing. The same mechanism already
        suppresses a bench's own redis containers when that bench points at a redis fm does not
        own (`compose_shape.py:270`); this is that rule one level up, on the shared stack, and with
        a second engine it is what keeps a postgres-only host from running a MariaDB as well.

        Two things the profile does NOT do, both learned from the redis side (`update.py:463`):
        it does not stop a service already running, and `compose up` silently IGNORES a service
        whose profile is inactive rather than failing. So the container is removed by name here,
        and started here too rather than left to the autostart, which cannot address it while the
        profile is off.

        `engines` is for a caller that already knows the answer and is about to change it -- `fm
        create` enables the server before `bench new-site` reaches for it, at which point the site
        that needs it is not on disk yet and the scan would answer with the old set.

        Two `fm create` runs on a host whose mariadb is not yet up both reach here with the same
        `needed`; the per-service lock (`service_lock_scope`) makes the loser wait instead of
        racing the winner's `docker compose up` for the same container name, and `_start_shared_service`
        tolerates the one case the lock cannot close -- a name conflict that lands anyway -- by
        checking whether the container is fm's own and already on its way up.
        """
        if engines is None:
            engines = self.engines_in_use()

        # Both names here are new as of the v1.0.0 rename: a host still on 0.19.0/0.20.0 compose
        # (`global-db`, no `postgres` at all), or one a migration's rollback put back
        # (migrate_1_0_0.SERVICE_RENAMES), has no profile under either name for this to flip --
        # and `fmx delete` now reaches here on exactly that host, having skipped the gate that
        # would otherwise have refused first (commands/__init__.py's BrokenHostCommand escape).
        # There is nothing BY that name to reconcile, old shape or partly-built, so skipping is
        # the fix: the alternative is `set_service_disabled` raising `ComposeServiceNotFound` for
        # a key that was never there to begin with.
        present = set(self.compose_file_manager.get_services_list())

        for service in DATABASE_SERVICES:
            if service not in present:
                continue
            needed = service in engines
            # Before the no-op shortcut below: a host whose postgres is ALREADY enabled changes no
            # profile, so a check that ran only on the transition would never fire on the one host
            # that needs it -- the one whose datadir predates an image fm has since bumped.
            if needed and service == "postgres":
                self.check_postgres_datadir_major()

            if self.compose_file_manager.is_service_profile_disabled(service) == (not needed):
                continue

            with service_lock_scope(service):
                self.compose_file_manager.set_service_disabled(service, disabled=not needed)
                self.compose_file_manager.write_to_file()

                if needed:
                    self.output.change_head(f"Starting fmx's {service}: a site on this host uses it")
                    self._start_shared_service(service)
                else:
                    self.output.effect(f"Stopped fmx's {service}: no site on this host uses it")
                    self.docker_client.compose.rm(services=[service], stop=True, force=True)

    def _pull_missing_images(self, services: list[str]) -> None:
        """Pull only the images `services` need that are not already on this daemon, then let the
        caller bring them up with `pull="never"`.

        mariadb/postgres are digest-pinned (templates/compose.images.yml) and `docker load` drops
        RepoDigests while keeping RepoTags, so a preloaded air-gapped host fails a straight digest
        resolve even though the bytes are already here -- `stock_image_present` is the check that
        accepts the paired tag as the same evidence. A blind `pull="missing"` does not know that
        and reaches for a registry that, air-gapped, is not there to answer.
        """
        all_images = self.compose_file_manager.get_all_images()
        candidates = services or list(all_images)
        missing = [s for s in candidates if s in all_images and not stock_image_present(self.docker_client, all_images[s])]
        if not missing:
            return
        try:
            # No `stream=False`: these are the stock images (mariadb, redis, the proxy), pulled
            # on a first install and whenever one moves, and capturing them left the user with a
            # single static line for the length of a multi-GB download.
            self.docker_client.compose.pull(services=missing)
        except DockerException as e:
            self.output.display_error(
                f"Could not start fmx's {', '.join(missing)}: {pull_failure_cause(all_images[missing[0]]['image'], e)}"
            )
            raise typer.Exit(1) from e

    def _up_resolving_loaded_images(self, services: list[str] | None = None, **up_kwargs) -> None:
        """`compose up` for a caller whose `up` can RECREATE a container -- `_pull_missing_images`
        + `pull="never"` is not enough there, because recreating is what makes compose resolve a
        service's image BY REFERENCE, and that resolution has the same RepoDigests gap
        `stock_image_present` works around: `pull="missing"` silently re-pulls a digest-pinned
        image `docker load` only loaded, and `pull="never"` refuses it outright with "No such
        image", even though the bytes are local under the paired tag. Each declared image is
        pointed at that tag for the duration of this one `up` when that is the only way docker
        can resolve it, then restored on the compose file afterwards so no drift check downstream
        (e.g. `_engine_already_upgraded`) ever sees anything but the pin.

        The substitution itself is decided by `loaded_image_tag`, not a bare `image_exists` on
        the tag: a paired tag with RepoDigests that disagree with the pin is a STALE pull, not a
        load, and substituting it would start the container on older bytes with no error (M18).

        Mirrors `migrate_1_0_0._up_resolving_loaded_images` -- same bug, but that one hangs off
        `MigrationServicesManager`, a separate class this one cannot share attributes with.
        """
        compose_file_manager = self.compose_file_manager
        all_images = compose_file_manager.get_all_images()
        targets = services if services else [
            name for name in all_images if not compose_file_manager.is_service_profile_disabled(name)
        ]

        substitute: dict[str, dict] = {}
        for service in targets:
            info = all_images[service]
            if self.docker_client.image_exists(info["image"]):
                continue
            tag = loaded_image_tag(self.docker_client, info)
            if tag is not None:
                substitute[service] = {"name": info["name"], "tag": tag}

        self._pull_missing_images(targets)

        if substitute:
            compose_file_manager.set_all_images(substitute)
            compose_file_manager.write_to_file()
        try:
            self.docker_client.compose.up(services=services or [], pull="never", **up_kwargs)
        finally:
            if substitute:
                compose_file_manager.set_all_images({service: all_images[service] for service in substitute})
                compose_file_manager.write_to_file()

    def _start_shared_service(self, service: str) -> None:
        """`compose up` for one of fm's own shared services (mariadb/postgres), tolerating a
        container-name conflict left by the OTHER half of this exact race.

        The service lock above serializes fm's own two processes, but it cannot make a conflict
        impossible on its own: the loser can still reach `compose up` a moment after the winner's
        container exists but before the winner's own call has returned (compose itself is not
        atomic against a second compose process), and docker refuses both with the same bare
        name-conflict text. The only way to tell "the other half of my own start" apart from a
        genuinely unrelated container squatting on the name is to ask docker who holds it -- so
        the conflict is resolved by re-checking that container's state, not by ignoring the error.
        """
        self._refuse_if_datadir_parked([service])
        self._pull_missing_images([service])
        try:
            self.docker_client.compose.up(services=[service], detach=True, pull="never")
        except DockerException as e:
            conflict_name = _conflicting_container_name(e)
            if conflict_name is None:
                raise
            if not self._conflict_is_our_own_start(service, conflict_name):
                self.output.display_error(
                    f"Starting fmx's {service} failed: a container named \"{conflict_name}\" already "
                    f"exists and is not fmx's own {service}, running and ready. Remove or rename it "
                    f"(`docker rm {conflict_name}`), then retry."
                )
                raise typer.Exit(1) from e
            self.output.effect(f"fmx's {service} was already being started by another fmx process; continuing")

    def _conflict_is_our_own_start(self, service: str, conflict_name: str) -> bool:
        """Whether `conflict_name` is fm's OWN `service` container, already running or on its way
        up -- the other half of this exact race, not a stranger that happens to share the name."""
        expected_name = self.compose_file_manager.get_container_names().get(service)
        if expected_name != conflict_name:
            return False

        labels = self.docker_client.container_labels([conflict_name]).get(conflict_name, {})
        if labels.get("com.docker.compose.project.config_files") != str(self.compose_path):
            return False

        state = self.docker_client.container_states(conflict_name).get(conflict_name, "")
        return state in ("running", "created", "restarting")

    def check_postgres_datadir_major(self) -> None:
        """Refuse to start fm's postgres against a datadir written by a different major.

        Postgres has no equivalent of MariaDB's MARIADB_AUTO_UPGRADE. Started against a datadir
        from another major it exits immediately with "database files are incompatible with
        server", and compose's `restart: always` turns that into a crash loop -- a container that
        keeps coming back and never serves, with the real sentence buried in `docker logs`.

        `PG_VERSION` in the datadir is the server's own record of which major wrote it, so the
        answer needs no running container and costs one file read.

        Named as a REFUSAL rather than an upgrade, because there is no safe automatic move: going
        up a major means a dump taken by the old server and a restore into a new datadir, and
        doing that silently on start is the one thing an operator must not discover afterwards.
        """
        marker = self.path / "postgres" / "data" / "pgdata" / "PG_VERSION"
        if not marker.is_file():
            return

        try:
            on_disk = marker.read_text().strip()
        except OSError:
            return

        service = self.compose_file_manager.yml.get("services", {}).get("postgres", {})
        image = str(service.get("image", ""))
        # A digest-pinned image (`postgres:18@sha256:...`) puts its hex digest after the LAST
        # colon, which a naive `rpartition(":")` mistakes for the major -- a hash that can never
        # equal `on_disk`, so the refusal could never fire. ImageRef is the one parser that knows
        # the digest comes last in docker's own grammar and separates it from the tag.
        tag = ImageRef.parse(image).tag
        wanted = tag.split(".")[0] if tag else ""
        if not on_disk or not wanted or on_disk == wanted:
            return

        self.output.display_error(
            f"fmx's postgres data was written by PostgreSQL {on_disk}, and fmx now runs {wanted}. "
            f"Postgres does not upgrade a datadir in place, so starting it would fail with "
            f"'database files are incompatible with server'. Dump every database with the {on_disk} "
            f"image, move {marker.parent} aside, and restore into the new one."
        )
        raise typer.Exit(1)

    def _refuse_if_datadir_parked(self, services: list[str] | None = None) -> None:
        """Refuse to start (or recreate) the engine while a migration rollback has the datadir
        moved aside. Starting over the gap is exactly how an empty bind-mount path gets a fresh,
        empty database created over it -- the migration itself clears this marker once the
        rollback resolves, successfully or not.

        Scoped to the parked engine: an empty list means the whole stack and always covers it,
        while starting a named sibling like the proxy is harmless and must stay possible, since
        a host mid-rollback is exactly where an operator needs the rest of the stack back.
        """
        marker = read_marker(self.path)
        if marker is None:
            return
        if services and marker.engine not in services:
            return
        self.output.display_error(
            f"The {marker.engine} datadir is parked mid-rollback at {marker.parked_to}. Starting the "
            "engine now would create an empty database over the gap. Resolve the rollback (or restore "
            "the parked directory by hand) before starting services."
        )
        raise typer.Exit(1)

    def database_server_info_for(self, engine) -> DatabaseServerServiceInfo:
        """Endpoint and root credentials for one of fm's OWN database servers.

        `self.database_manager` is and stays the mariadb one, because everything that predates a
        second engine reaches for it by that name. Anything that knows WHICH engine it wants asks
        here instead, and gets a server whose host is that engine's compose service and whose
        password is that engine's own secret -- so a credential can only ever travel to the server
        it was minted for.
        """
        from frappe_manager.site_manager.bench_config import DatabaseEngine

        if engine is DatabaseEngine.postgres:
            secret = self.path / "secrets" / "postgres_root_password.txt"
            if not secret.is_file():
                # Minted by `create` and by the v1.0.0 services migration, so a host reaching here
                # without one was migrated by a path that added the service but not its secret.
                # A bare FileNotFoundError from this depth named neither the file nor the fix.
                raise DatabaseServicePasswordNotFound(
                    "postgres",
                    f"No postgres root password at {secret}. Run 'fmx services migrate' to mint one.",
                )
            return DatabaseServerServiceInfo(
                host="postgres",
                # The superuser the official image creates, and the login Frappe's postgres
                # setup_db falls back to. Not `root`.
                user="postgres",
                port=5432,
                password=secret.read_text().strip(),
            )
        return self._resolved_database_manager().database_server_info

    def database_manager_for(self, engine) -> DatabaseServiceManager:
        """The manager for one of fm's OWN database servers, keyed by engine.

        `self.database_manager` is and stays the mariadb one, for the same reason
        :meth:`database_server_info_for` stays mariadb by default: everything that predates a
        second engine reaches for it by that name.

        An engine this does not know RAISES rather than falling back. The fallback is the exact
        shape of the bug this method exists to remove: a wrong manager answers "no such database"
        about a server the schema was never on, the caller reports a drop it did not perform, and
        delete then destroys the only record of the schema name. `DatabaseEngine` is a `StrEnum`,
        so a plain `"postgres"` string is `==` but not `is` the member and would land here.
        """
        from frappe_manager.site_manager.bench_config import DatabaseEngine

        if engine is DatabaseEngine.postgres:
            from frappe_manager.services_manager.postgres_service_manager import PostgresManager

            return PostgresManager(
                self.database_server_info_for(engine),
                self.compose_file_manager,
                self.docker_client,
                output_handler=self.output,
            )
        if engine is not DatabaseEngine.mariadb:
            raise ValueError(f"no fm-managed database server for engine {engine!r}")
        return self._resolved_database_manager()

    def _resolved_database_manager(self) -> DatabaseServiceManager:
        """fm's own mariadb manager, built here if `entrypoint_checks` never wired it.

        `entrypoint_checks` builds `self.database_manager` eagerly for ordinary commands, right
        after the stack is confirmed up -- always against the literal "mariadb", because by the
        time it gets there the pre-rename gate above it has already refused or returned early
        for an unwireable host. `fmx delete` does not reach `entrypoint_checks` at all: it
        tolerates a broken host (commands/__init__.py), the same escape `self uninstall` has,
        and that escape skips the whole method -- so a bench whose schema needs dropping has to
        resolve its own server here, by whichever of the two names the compose file actually
        carries. Memoized, so a multi-site bench dropping more than one schema in the same run
        does not re-read the root password file per site.
        """
        manager = getattr(self, "database_manager", None)
        if manager is not None:
            return manager
        present = set(self.compose_file_manager.get_services_list())
        name = next((n for n in ("mariadb", "global-db") if n in present), None)
        if name is None:
            raise ComposeServiceNotFound(
                "mariadb",
                "has neither a 'mariadb' nor a 'global-db' compose service -- there is no "
                "database server on this host to drop a schema from.",
            )
        self.database_manager = MariaDBManager(
            DatabaseServerServiceInfo.import_from_compose_file(name, self.compose_file_manager),
            self.compose_file_manager,
            self.docker_client,
            output_handler=self.output,
        )
        return self.database_manager

    def wait_for_database_services(self, services: list[str] | None = None) -> None:
        """Block until every database engine this host actually enables answers a client.

        Compose marks a container "running" the moment its entrypoint execs, well before
        MariaDB finishes crash recovery / `MARIADB_AUTO_UPGRADE` (or postgres replays its WAL),
        and the first query run against a server in that window sees "Can't connect to server"
        instead of the real answer -- exactly what raced `fmx migrate` immediately after the
        shared stack was (re)started. Call this right after any `compose up` of the shared
        services, before anything queries them.

        `services` is the set just (re)started, so a caller that already knows which of
        `mariadb`/`postgres` it touched can pass it directly; `None` re-derives it from the
        currently ENABLED (non `disabled`-profile) services, so a host with every site on an
        external database -- neither engine running -- waits on nothing.

        Resolved by NAME, not by fixed string: a host still on 0.19.0/0.20.0 compose carries
        `global-db`, not `mariadb`, until `fmx services migrate`'s own rename step reaches it --
        and that migration starts the shared stack and queries it (the whole-engine dump) BEFORE
        the rename runs. Checking only "mariadb" left this method a no-op for exactly that window,
        so the dump raced the server's own startup with nobody waiting at all.
        """
        if services is None:
            services = self.compose_file_manager.get_services_list(exclude_disabled=True)
        active = set(services)

        mariadb_name = next((name for name in ("mariadb", "global-db") if name in active), None)
        if mariadb_name is not None:
            MariaDBManager(
                DatabaseServerServiceInfo.import_from_compose_file(mariadb_name, self.compose_file_manager),
                self.compose_file_manager,
                self.docker_client,
                output_handler=self.output,
            ).wait_till_db_start()

        if "postgres" in active:
            from frappe_manager.services_manager.postgres_service_manager import PostgresManager
            from frappe_manager.site_manager.bench_config import DatabaseEngine

            PostgresManager(
                self.database_server_info_for(DatabaseEngine.postgres),
                self.compose_file_manager,
                self.docker_client,
                output_handler=self.output,
            ).wait_till_db_start()

    def switched_off_reason(self, service: str) -> str | None:
        """Why `service` will not respond to a start or a restart, or None when it will.

        docker compose cannot address a service whose profile is inactive: `compose up` IGNORES it
        and `compose restart` fails with "no such service". Either way the command would report
        work it did not do, so every command that drives a named service asks here first.
        """
        if not self.compose_file_manager.is_service_profile_disabled(service):
            return None
        return (
            f"{service} is switched off: no site on this host uses it. "
            f"It starts by itself when a bench that needs it is created."
        )

    def start_disabled_database_service(self, service: str) -> None:
        """An explicit `fmx services start <service>` for a database service the `disabled`
        profile has switched off, asked for by name rather than by a bench that needs it.

        Not pinned on: this only flips the profile and starts the container, the same two steps
        `reconcile_database_services` takes for a newly-needed engine. The next reconcile --
        the next create or delete, or any other command's own entrypoint check -- still finds no
        site using it and switches it back off, exactly as if this call had never happened.
        """
        if service == "postgres":
            self.check_postgres_datadir_major()

        with service_lock_scope(service):
            self.compose_file_manager.set_service_disabled(service, disabled=False)
            self.compose_file_manager.write_to_file()
            self._start_shared_service(service)

        # Compose marks a container "running" the moment its entrypoint execs, well before the
        # engine actually answers a client (crash recovery, WAL replay) -- see start_service's
        # own comment. Without this an operator-requested `fmx services start mariadb` on an
        # otherwise-empty host could report "Started" over a database still crash-looping.
        self.wait_for_database_services([service])

        self.output.effect(
            f"Started fmx's {service}. No site uses it yet, so fmx stops it again at the next "
            f"start or delete that finds none."
        )

    def heal_unstarted_stack(self) -> None:
        """Re-validate a services install that exists on disk but has never had a container.

        A first install that failed at `compose up` leaves the directory behind, and creation is
        skipped from then on -- so whatever the rendered compose asks for is replayed on every
        later command, including the thing docker refused. Re-picking the host-dependent parts
        here is what lets "fix the cause and run it again" work, instead of forcing an uninstall
        and a fresh pull of the whole stack.

        Only when NOTHING of the stack exists. A stopped-but-created stack is a deliberate state
        (`fm services stop`), and re-rendering under it would renumber networks its containers
        are attached to.
        """
        if not self.compose_path.exists():
            return
        try:
            if self.docker_client.compose.get_all_services_status():
                return
        except Exception:
            return

        self.output.change_head("Re-checking the global services setup")
        self._forget_unusable_subnets()
        self.configure_shared_networks()
        self.compose_file_manager.write_to_file()

    def _forget_unusable_subnets(self) -> None:
        """Drop a recorded subnet whose network does not exist and whose range is now taken.

        Recorded normally wins, because renumbering a live network strands the containers on it.
        But a range recorded by an install that never came up is not live -- and if it is the very
        thing docker refused ("Pool overlaps with other one on this address space"), keeping it
        makes every retry fail identically. Only a range that is BOTH absent from docker and
        overlapping something else is forgotten.
        """
        fm_config = FMConfigManager.import_from_toml()
        existing = set(self.docker_client.network_ls())
        used = get_docker_network_subnets()
        changed = False

        for network, field in (("fm-frontend-network", "subnet_cidr"), ("fm-backend-network", "backend_subnet_cidr")):
            cidr = getattr(fm_config.network, field, None)
            if not cidr or network in existing:
                continue
            if any(ipaddress.IPv4Network(cidr).overlaps(u) for u in used):
                self.output.debug(f"Picked a different range for {network}: {cidr} is taken on this host now")
                setattr(fm_config.network, field, None)
                if field == "subnet_cidr":
                    fm_config.network.proxy_ip = None
                changed = True

        if changed:
            fm_config.export_to_toml()

    def sync_proxy_gid(self) -> tuple[int, int] | None:
        """Re-derive this host's live docker group id and correct nginx-proxy's baked gid when
        it drifted. Returns ``(old_gid, new_gid)`` when the compose file was rewritten, ``None``
        otherwise.

        The gid is a property of THIS host, not of the install: CI run 47676267818 built a
        fixture on a runner where the docker group was gid 111 and restored it on one where it
        was 112, and the proxy ran `1001:111` against a socket owned by 112 -- blind from its
        first second, with no error anywhere but its own container log. Re-deriving on every
        shared-services start makes a moved or restored install self-heal instead of going
        silently blind. The caller still has to RECREATE nginx-proxy for a correction here to
        reach it: a compose edit alone is invisible to a container already running.

        Left untouched (returns ``None``) when there is nothing safer to write: Darwin never
        bakes an explicit user (Docker Desktop maps uid/gid itself), and a host whose "docker"
        group has disappeared entirely gets no rewrite -- a stale gid is no worse a guess than
        one derived from a group that no longer exists, and the existing value is left for
        `proxy_docker_gid_mismatch` to report rather than overwritten with a guess.
        """
        if platform.system() == "Darwin":
            return None
        current_user = self.compose_file_manager.get_user("nginx-proxy")
        if not current_user or ":" not in str(current_user):
            return None
        docker_gid = get_unix_groups().get("docker")
        if docker_gid is None:
            return None
        uid, _, gid = str(current_user).partition(":")
        if not gid.isdigit() or int(gid) == docker_gid:
            return None
        self.compose_file_manager.set_user("nginx-proxy", uid, docker_gid)
        self.compose_file_manager.write_to_file()
        return int(gid), docker_gid

    def proxy_docker_gid_mismatch(self) -> tuple[int, int] | None:
        """``(baked_gid, host_gid)`` when the RUNNING nginx-proxy container's own gid disagrees
        with this host's live docker group right now, ``None`` when they agree or either side
        is unknown.

        The backstop `fmx services info` shows for the state self-healing could not reach:
        every OBSERVE_ONLY command -- `fmx services info` itself included -- never runs
        `sync_proxy_gid` (that only runs on the general start gate), and a recreate attempted
        there can itself fail. Asks the CONTAINER, not the compose file: `sync_proxy_gid` may
        already have corrected the file on disk without a recreate landing, and only what the
        daemon actually baked into the running container says whether the socket is readable
        right now, so this cannot false-positive on a host where the file and the container
        agree. A probe that cannot tell (Darwin, no live docker group, no running proxy
        container) is not evidence and returns None, same rule every other leftover check in
        this codebase follows.
        """
        if platform.system() == "Darwin":
            return None
        docker_gid = get_unix_groups().get("docker")
        if docker_gid is None:
            return None
        container_name = self.compose_file_manager.get_container_names().get("nginx-proxy")
        if not container_name:
            return None
        baked = self.docker_client.container_user(container_name)
        if not baked or ":" not in str(baked):
            return None
        _, _, baked_gid = str(baked).partition(":")
        if not baked_gid.isdigit():
            return None
        baked_gid_int = int(baked_gid)
        if baked_gid_int == docker_gid:
            return None
        return baked_gid_int, docker_gid

    def entrypoint_checks(self, start=False):
        # A directory with no compose file is NOT an install: `fmx self uninstall` leaves one behind
        # whenever nginx-proxy's root-owned cache dirs defeat the removal, and the next `fmx create`
        # then refused with "global services has taken a down" instead of provisioning. `create()`
        # is mkdir-exist_ok throughout, so re-running it over the husk is safe.
        if not self.path.exists() or not self.compose_path.exists():
            # Everything from here to a running stack is ONE transaction. Creating the directory
            # used to be guarded alone, and `compose up` was a separate call outside the try --
            # true when the rollback was written, false since `start=` was folded in. So every
            # reason a daemon refuses an up (a port already bound, a name already taken, a subnet
            # clash, an unreachable registry) left a services directory behind, which made the
            # next command skip creation and replay the same failing up, forever.
            self._networks_before_install = set(self.docker_client.network_ls())
            self._created_this_run = True
            try:
                self.create(clean_install=True)
                missing = [
                    service
                    for service, info in self.compose_file_manager.get_all_images().items()
                    if not stock_image_present(self.docker_client, info)
                ]
                if missing:
                    # Streamed for the same reason as _pull_missing_images: this is the FIRST
                    # install's download, and silence here is a user's first impression of fmx.
                    self.docker_client.compose.pull(services=missing)
                self.output.effect(
                    f"Created global services [blue]{', '.join(self.compose_file_manager.get_services_list())}[/blue]",
                )
                self.ensure_shared_networks()
                if start:
                    self.docker_client.compose.up(services=[], detach=True, pull="never")
            except Exception as e:
                # display_error does not raise, so the ServicesNotCreated wrapper below actually
                # propagates and the caller's `except ServicesNotCreated: remove_itself()` cleanup
                # gets to remove the half-built install.
                self.output.display_error("Error while setting up the global services")
                raise ServicesNotCreated(f"Not able to create global services. {_cause_line(e)}{_port_hint(e)}") from e

        if not self.compose_path.exists():
            raise ServicesComposeNotExist(
                f"Seems like global services has taken a down. No compose file found at {self.compose_path}.",
            )

        # A pre-v1.0.0 install still has `global-db`/`global-nginx-proxy` in its services
        # compose. Commands whitelisted past the migration gate (`fm list`, `fm compose`, ...)
        # reach this init anyway, and against the old names it dies deep inside MariaDBManager
        # with a missing-password error that says nothing about the actual problem. Detect the
        # old shape and refuse with the fix. Not legacy support: nothing here can run on it.
        # The migration commands and the `self` family stay usable because they ARE the way
        # out (this check runs before their command bodies get to do the cutover); for them
        # the database manager below stays unwired, since it cannot be built against the old
        # names either. `invoked_subcommand` carries the FULL command path ("services
        # migrate"), so the escape hatch does not open for `fm services start`.
        command = self.invoked_subcommand or ""
        old_names = self.compose_file_manager.get_services_list()
        if "global-db" in old_names and "mariadb" not in old_names:
            if command not in MIGRATION_COMMANDS and command.split(" ")[0] != "self":
                self.output.display_error("The global services predate the v1.0.0 rename (global-db -> mariadb). "
                    "Run 'fmx services migrate' to cut this install over.")
                raise typer.Exit(1)
            return

        if start:
            # The root callback passes the FULL command path ("services migrate"); for the
            # sub-Typers the group name comes first. The services/self families act ON the
            # global stack (stop/start/shell/self stop) and must be able to run against a
            # deliberately stopped stack instead of silently starting it first. `compose` is a
            # diagnostic passthrough to docker compose: `fm compose BENCH ps` against a stopped
            # stack must report it stopped, not boot it. Observers (fm list, fm info, ...) hold
            # no host lock so they can run DURING a migration -- an auto-start here would boot
            # the half-migrated stack; they report the stack as they find it instead.
            if command.split(" ")[0] not in STACK_AUTOSTART_EXEMPT_PREFIXES and command not in OBSERVE_ONLY_COMMANDS:
                self._refuse_if_datadir_parked()
                # A previous first install may have died at `compose up`, leaving a directory that
                # makes creation be skipped forever. Re-validate before replaying its compose.
                self.heal_unstarted_stack()
                for name in self.ensure_shared_networks():
                    self.output.info(f"Recreated missing shared network {name}")
                services = self.compose_file_manager.get_services_list(exclude_disabled=True)
                containers = self.compose_file_manager.get_container_names().values()
                all_statuses = self.docker_client.compose.get_all_services_status()
                running_statuses = {
                    status["Service"]: status["State"] for status in all_statuses if status.get("Name") in containers
                }
                all_running = all(running_statuses.get(s) == "running" for s in services)

                gid_correction = self.sync_proxy_gid()
                if gid_correction is not None:
                    old_gid, new_gid = gid_correction
                    if running_statuses.get("nginx-proxy") == "running":
                        # A compose edit alone is invisible to an ALREADY-running container;
                        # only a recreate re-reads `user:` off disk.
                        try:
                            self.docker_client.compose.up(services=["nginx-proxy"], detach=True, force_recreate=True, pull="never")
                        except Exception:
                            # The corrected gid stays on disk either way, so the NEXT start
                            # retries this same recreate; `proxy_docker_gid_mismatch` (fmx
                            # services info) is the backstop while it keeps failing.
                            self.output.warning(
                                f"The shared proxy can't read Docker since this server's docker group changed ({old_gid} to {new_gid}). "
                                "Sites may not load until `fmx services restart nginx-proxy --recreate` succeeds"
                            )
                        else:
                            self.output.effect(
                                f"The shared proxy couldn't read Docker after this server's docker group changed ({old_gid} to {new_gid}); fixed and restarted it"
                            )
                    # An already-stopped/absent proxy picks up the corrected compose file the
                    # moment it is next created, below -- no separate action needed here.

                if not all_running:
                    stopped = [s for s in services if running_statuses.get(s) != "running"]
                    displaced = self.free_pinned_proxy_address()
                    try:
                        # Not `_pull_missing_images` + `pull="never"`: the gid-sync rewrite just
                        # above this can leave a stopped/absent nginx-proxy with a compose file
                        # that no longer matches any existing container, and a changed service
                        # definition is exactly what makes compose RECREATE rather than just start
                        # -- which is what makes it resolve an image by reference at all.
                        self._up_resolving_loaded_images(services=[], detach=True)
                    except Exception as e:
                        # Docker's own text is a bare "Address already in use" that names neither
                        # the address nor what holds it, while every site on the host is down.
                        self._explain_address_conflict(e)
                        raise
                    finally:
                        self.reattach_to_frontend(displaced)
                    # Before "Started": compose can mark a container "running" while MariaDB is
                    # still mid crash-recovery, and the very next caller back here is often a
                    # migration's db backup, querying within a second of this returning.
                    self.wait_for_database_services(services=stopped)
                    # After the up, not before it: the old line announced the start while the
                    # containers were still down, and stood even if the up then failed.
                    self.output.effect(f"Started global services [blue]{', '.join(stopped)}[/blue]")

        self.database_manager: DatabaseServiceManager = MariaDBManager(
            DatabaseServerServiceInfo.import_from_compose_file("mariadb", self.compose_file_manager),
            self.compose_file_manager,
            self.docker_client,
            output_handler=self.output,
        )

        # After `database_manager` is wired, because reconciling may have to wait for the server to
        # accept connections. Skipped for the same commands the autostart above skips -- an observer
        # reports the stack as it finds it, and the services/self families act ON the stack -- plus:
        #
        # - the migration commands, which own the stack's lifecycle for the length of their run and
        #   dump every database through it;
        # - `create`, whose bench is not on disk yet, so the scan would answer No and stop a server
        #   the command is about to need. `fm create` enables it itself, at the point it knows.
        reconcile_skip = set(MIGRATION_COMMANDS) | {"create"} | set(OBSERVE_ONLY_COMMANDS)
        if command.split(" ")[0] not in STACK_AUTOSTART_EXEMPT_PREFIXES and command not in reconcile_skip:
            self.reconcile_database_services()

    def init(self):
        current_system = platform.system()

        template_name = "docker-compose.services.tmpl"
        if current_system == "Darwin":
            template_name = "docker-compose.services.osx.tmpl"

        self.compose_file_manager = ComposeFile(self.compose_path, template_name=template_name)
        self.docker_client = DockerClient(compose_file_path=self.compose_path, output=self.output)

        # Transition wiring, not legacy support: on a pre-v1.0.0 compose the proxy service is
        # still `global-nginx-proxy`, and ProxyStoragePaths resolves its volumes eagerly -- so
        # `fm migrate` (the only command allowed to run against that compose, see
        # entrypoint_checks) could never construct this manager to perform the cutover. The
        # storage DIRECTORIES are identical under either name.
        proxy_service = "nginx-proxy"
        if self.compose_path.exists():
            services_list = self.compose_file_manager.get_services_list()
            if "nginx-proxy" not in services_list and "global-nginx-proxy" in services_list:
                proxy_service = "global-nginx-proxy"
        self.proxy_storage = ProxyStoragePaths(proxy_service, self.compose_file_manager)
        self.nginx_controller = NginxController(proxy_service, self.compose_file_manager, self.docker_client)

        self.proxy_manager = type(
            "ProxyManager",
            (),
            {
                "dirs": self.proxy_storage.dirs,
                "restart": self.nginx_controller.restart,
                "reload": self.nginx_controller.reload,
            },
        )()

        self.fm_headers_path: Path = self.proxy_storage.dirs.confd.host / "fm_headers.conf"
        self.set_frappe_headers_conf()
        self.set_forwarded_trust_conf()
        self.set_fm_dropins_conf()

    def set_frappe_headers_conf(self):
        """Refresh nginx-proxy's fm_headers.conf, but only when its content actually changes.

        `init()` runs on every fm invocation, so an unconditional write touched a file inside a
        running proxy's config directory for read-only commands like `fm list` and `fm info` --
        enough to fail on a read-only mount or under a second user, and to make the file's mtime
        lie about when the proxy config last changed. The comparison is also what upgrades an
        existing install: the file is rewritten whenever fm ships different content for it.
        """
        if not self.fm_headers_path.parent.exists():
            return

        # Included in nginx's http context, so it covers every generated vhost and nginx's own
        # error pages -- nginx-proxy only set `server_tokens off` inside its default server,
        # leaving `Server: nginx/<version>` on every bench response. The replacement header
        # deliberately carries no version.
        template_path: Path = get_template_path("fm_headers.conf.tmpl")
        desired = Template(template_path.read_text()).render()

        if self.fm_headers_path.exists() and self.fm_headers_path.read_text() == desired:
            return

        self.fm_headers_path.write_text(desired)

    def set_forwarded_trust_conf(self) -> bool:
        """Refresh the proxy's `$fm_client_scheme` / `$fm_https_suffix` table. True when it changed.

        Written on every `init()`, like `fm_headers.conf` and for the same reason: the per-domain
        redirect blocks reference these variables, so a host whose conf.d lost the file would make
        the proxy refuse to start. Unconditional presence is the invariant -- with nothing trusted
        the table still renders, and `$fm_client_scheme` falls through to `$scheme`.
        """
        confd = Path(self.proxy_storage.dirs.confd.host)
        if not confd.exists():
            return False

        fm_config = FMConfigManager.import_from_toml()
        ranges = trusted_ranges(confd)
        # A trusted front owns the PUBLIC port; fm's published port is the one behind it, and
        # putting that in a redirect sends the browser somewhere only the front can reach (worse
        # with `--bind`, where nothing outside this machine can). fm cannot discover the front's
        # port, so it emits none and the browser keeps the one it was already using.
        suffix = "" if ranges else fm_config.proxy.https_suffix
        desired = build_proxy_trust_conf(ranges, suffix)

        conf_path = confd / PROXY_TRUST_CONF_FILENAME
        if conf_path.exists() and conf_path.read_text() == desired:
            return False

        conf_path.write_text(desired)
        return True

    def set_fm_dropins_conf(self) -> bool:
        """Refresh confd/fm.conf, the http-context bootstrap for fm.d fragments. True when it changed.

        Unconditional and written on every `init()`/`create()`, like `fm_headers.conf`: both
        included directories can be empty or absent and nginx still accepts the wildcard include
        (measured), so there is nothing to gate on. Writing it before any fragment exists is what
        turns a later move of a concern into `fm.d/global` or `fm.d/standalone` into a write plus
        a delete, not a compose or template change.
        """
        confd = Path(self.proxy_storage.dirs.confd.host)
        if not confd.exists():
            return False

        desired = (
            "include /etc/nginx/fm.d/global/*.conf;\n"
            "include /etc/nginx/fm.d/standalone/*.conf;\n"
        )

        conf_path = confd / FM_DROPINS_CONF_FILENAME
        if conf_path.exists() and conf_path.read_text() == desired:
            return False

        conf_path.write_text(desired)
        return True

    def apply_proxy_ports(self, http: int | None = None, https: int | None = None, bind: str | None = None) -> bool:
        """Push the proxy's published host ports onto its compose service. True when it changed.

        Only the HOST side moves (`8080:80`): the container keeps listening on 80/443 because every
        bench container resolves its own domains to the proxy at those ports, and moving the
        listener breaks every server-side self-call a site makes.

        The ports are ARGUMENTS, with `[proxy]` only as the default for callers reconciling an
        existing install. Re-reading the config here made the caller's write-then-call ordering
        load-bearing and invisible: `fm services ports` computed the ports it wanted, and this
        silently answered about whatever was still on disk.
        """
        proxy = FMConfigManager.import_from_toml().proxy
        http = proxy.http_port if http is None else http
        https = proxy.https_port if https is None else https
        bind = proxy.bind if bind is None else bind
        host = f"{bind}:" if bind else ""
        desired = [f"{host}{http}:80", f"{host}{https}:443"]

        try:
            service = self.compose_file_manager.yml["services"]["nginx-proxy"]
        except KeyError:
            return False

        if [str(entry) for entry in service.get("ports", [])] == desired:
            return False

        service["ports"] = desired
        return True

    def apply_forwarded_trust_env(self) -> bool:
        """Set `TRUST_DOWNSTREAM_PROXY` on the proxy from whether anything is trusted. True on change.

        `true` passes a CLIENT-supplied `X-Forwarded-Proto` straight through, which is required
        when a front in front of fm is the only thing that knows the visitor's scheme. With nothing
        in front, fm knows the scheme for certain from the connection itself, so passing a
        stranger's claim inward buys nothing and lets anyone assert https over plaintext: the
        default there is `false`. fm's own redirect is immune either way (it reads
        `$fm_client_scheme`), but gunicorn reads the raw header and cannot be protected from here.
        """
        trusted = bool(trusted_ranges(Path(self.proxy_storage.dirs.confd.host)))
        desired = "true" if trusted else "false"

        try:
            service = self.compose_file_manager.yml["services"]["nginx-proxy"]
        except KeyError:
            return False

        environment = service.setdefault("environment", {})
        if not isinstance(environment, dict):
            return False
        if str(environment.get("TRUST_DOWNSTREAM_PROXY", "")) == desired:
            return False

        environment["TRUST_DOWNSTREAM_PROXY"] = desired
        return True

    def reconcile_standalone_vhosts(self) -> list[str]:
        """Rebuild the standalone (non-bench) vhosts from external_domains.toml. Returns what changed.

        Runs before the proxy comes up, so a conf.d that lost these files -- recreated container,
        restored services directory -- serves the external domains again instead of 503, and their
        HTTP-01 renewals keep working. Nothing else rebuilds them: fm_headers.conf is rewritten
        above and default.conf belongs to docker-gen.
        """
        from frappe_manager.ssl_manager.external_domain_manager import ExternalDomainConfigManager
        from frappe_manager.ssl_manager.standalone_nginx_config_manager import (
            StandaloneNginxConfigManager,
            reconcile_standalone_configs,
        )

        dirs = self.proxy_storage.dirs
        if not dirs.confd.host.exists():
            return []

        external_manager = ExternalDomainConfigManager(self.path / "nginx-proxy" / "external_domains.toml")
        domains = external_manager.list_domains()
        if not domains:
            return []

        certs_dir = Path(dirs.certs.host)
        manager = StandaloneNginxConfigManager(
            conf_dir=dirs.confd.host,
            webroot_dir_container=dirs.html.container,
            certs_dir_container=dirs.certs.container,
        )

        def certificate_linked(domain: str) -> bool:
            # `lexists`, NOT `exists`: certs/<domain>.crt is a symlink whose target is the
            # CONTAINER path (/usr/share/nginx/ssl/...), so it never resolves on the host and
            # `exists()` answers False for every certificate fm has ever issued -- which would
            # downgrade a working HTTPS vhost to the challenge-only one on the next start.
            return os.path.lexists(certs_dir / f"{domain}.crt")

        repaired = reconcile_standalone_configs(
            manager, {entry.domain: certificate_linked(entry.domain) for entry in domains}
        )

        # The http01 challenge fragment rides vhost.d into docker-gen's own block, which is what
        # keeps a renewal working once the external project serves the domain; a restored
        # services directory must grow it back the same way it regrows the vhosts above.
        from frappe_manager.services_manager.proxy_dropins import ProxyDropins
        from frappe_manager.ssl_manager.proxy_conf import acme_webroot_conf

        dropins = ProxyDropins.for_services_path(self.path)
        for entry in domains:
            if entry.ssl_type == "letsencrypt" and (entry.challenge_type or "http01") == "http01":
                if dropins.set(entry.domain, "acme-challenge", acme_webroot_conf(dirs.html.container)) and entry.domain not in repaired:
                    repaired.append(entry.domain)

        return repaired

    def configure_shared_networks(self) -> None:
        """Give both shared networks a subnet this host does not already use, and pin the proxy IP.

        BOTH networks are sized. The backend used to keep the template's fixed 10.2.0.0/16, so a
        host where something already owned that range got a frontend moved clear of the clash and
        a backend that still collided -- "invalid pool request: Pool overlaps with other one on
        this address space", failing the whole `compose up` on the very first command.

        A range already recorded in fm_config is reused, never reassigned: the networks exist at
        those addresses and containers are attached to them.
        """
        fm_config = FMConfigManager.import_from_toml()

        if not fm_config.network.configured:
            running = detect_running_network("fm-frontend-network", docker=self.docker_client)
            if running:
                subnet_cidr = running["subnet_cidr"]
                # The proxy may not be attached yet; pick a free IP in the subnet instead of
                # persisting an empty address.
                proxy_ip = running["proxy_ip"] or pick_proxy_ip(subnet_cidr, "fm-frontend-network")
                fm_config.network.subnet_cidr = subnet_cidr
                fm_config.network.proxy_ip = proxy_ip
                fm_config.export_to_toml()
                self.output.debug(f"Detected running network: {subnet_cidr}, proxy at {proxy_ip}")
            else:
                self.output.change_head("Configuring global frontend network")
                cidr = find_available_subnet(get_docker_network_subnets())
                net_config = compute_network_config(str(cidr), "fm-frontend-network")
                fm_config.network.subnet_cidr = net_config["subnet_cidr"]
                fm_config.network.proxy_ip = net_config["proxy_ip"]
                fm_config.export_to_toml()
                self.output.info(f"Assigned subnet {net_config['subnet_cidr']}, proxy IP {net_config['proxy_ip']}")

        if not fm_config.network.backend_subnet_cidr:
            running_backend = detect_running_network("fm-backend-network", docker=self.docker_client)
            if running_backend:
                fm_config.network.backend_subnet_cidr = running_backend["subnet_cidr"]
            else:
                # The frontend's range is excluded explicitly: it may have just been chosen and
                # not created yet, so docker cannot report it as used.
                used_subnets = get_docker_network_subnets()
                if fm_config.network.subnet_cidr:
                    used_subnets.append(ipaddress.IPv4Network(fm_config.network.subnet_cidr))
                fm_config.network.backend_subnet_cidr = str(find_available_subnet(used_subnets))
                self.output.info(f"Assigned backend subnet {fm_config.network.backend_subnet_cidr}")
            fm_config.export_to_toml()

        for network, cidr in (
            ("frontend-network", fm_config.network.subnet_cidr),
            ("backend-network", fm_config.network.backend_subnet_cidr),
        ):
            if not cidr:
                continue
            try:
                self.compose_file_manager.yml["networks"][network]["ipam"]["config"][0]["subnet"] = cidr
            except (KeyError, IndexError):
                # The operator SET this in fm_config and it silently never lands on disk, so the
                # services come up on an address range they did not choose.
                self.output.warning(
                    f"Configured subnet {cidr} could not be applied to the {network} network: the "
                    "rendered compose file has no ipam config to pin it to, so it comes up on "
                    "whatever subnet docker picks"
                )

        # Pin the proxy's static IP without dropping any other networks it's on
        if fm_config.network.proxy_ip:
            try:
                proxy_service = self.compose_file_manager.yml["services"]["nginx-proxy"]
                nets = proxy_service.get("networks")
                if isinstance(nets, list):
                    nets = {name: {} for name in nets}
                elif not isinstance(nets, dict):
                    nets = {}
                entry = nets.get("frontend-network")
                if not isinstance(entry, dict):
                    entry = {}
                entry["ipv4_address"] = fm_config.network.proxy_ip
                nets["frontend-network"] = entry
                proxy_service["networks"] = nets
            except KeyError:
                self.output.warning(
                    f"Configured proxy IP {fm_config.network.proxy_ip} could not be applied: the "
                    "rendered compose file has no nginx-proxy service to pin it to, so nginx-proxy "
                    "keeps its previous address"
                )

    def free_pinned_proxy_address(self) -> str | None:
        """Detach whatever container is sitting on the proxy's pinned address. Returns its name.

        Docker hands the first free address in the range to the first container that joins, so a
        proxy that is down for a moment -- a reboot, `fm services stop`, a migration -- loses its
        own address to the next bench container that starts. The proxy then refuses to start with
        a bare `Address already in use` and EVERY site on the host is down.

        Only DETACHES here. Reconnecting straight away hands the same address back -- docker
        gives out the lowest free one, which is exactly the address just released -- so the
        caller must bring the proxy up first and then call `reattach_to_frontend`.
        """
        from frappe_manager.utils.docker import run_command_with_exit_code

        pinned = FMConfigManager.import_from_toml().network.proxy_ip
        if not pinned:
            return None

        holder = self._container_on_address("fm-frontend-network", pinned)
        if not holder:
            return None

        # Captured BEFORE the disconnect: `docker network connect` with no `--alias` reattaches
        # the container with an empty alias list, silently dropping the compose service alias it
        # was reachable by until something recreates it.
        self._displaced_aliases = self._network_aliases("fm-frontend-network", holder)

        self.output.warning(f"{holder} is holding the global proxy's address {pinned}; moving it")
        try:
            run_command_with_exit_code(["docker", "network", "disconnect", "fm-frontend-network", holder], stream=False)
        except Exception as e:
            self.output.warning(
                f"Could not move {holder} off {pinned} ({e}). The proxy will refuse to start until "
                f"that container is restarted."
            )
            return None
        return holder

    def reattach_to_frontend(self, container: str | None) -> None:
        """Put a container detached by `free_pinned_proxy_address` back, aliases and all."""
        if not container:
            return
        from frappe_manager.utils.docker import run_command_with_exit_code

        command = ["docker", "network", "connect"]
        for alias in getattr(self, "_displaced_aliases", []):
            command += ["--alias", alias]
        command += ["fm-frontend-network", container]

        try:
            run_command_with_exit_code(command, stream=False)
        except Exception as e:
            self.output.warning(f"Could not reconnect {container} to the shared network ({e}); restart it")

    @staticmethod
    def _network_aliases(network: str, container: str) -> list[str]:
        """The container's aliases on `network`, empty when docker reports none."""
        from frappe_manager.utils.docker import run_command_with_exit_code

        template = (
            '{{range $n, $c := .NetworkSettings.Networks}}{{if eq $n "' + network + '"}}'
            "{{range $c.Aliases}}{{.}} {{end}}{{end}}{{end}}"
        )
        try:
            out = run_command_with_exit_code(["docker", "inspect", "--format", template, container], stream=False)
        except Exception:
            return []
        return "\n".join(out.stdout).split()  # type: ignore[union-attr]

    @staticmethod
    def _container_on_address(network: str, address: str) -> str | None:
        """The non-proxy container holding `address` on `network`, if any."""
        from frappe_manager.utils.docker import run_command_with_exit_code

        try:
            out = run_command_with_exit_code(
                [
                    "docker",
                    "network",
                    "inspect",
                    "--format",
                    "{{range .Containers}}{{.Name}} {{.IPv4Address}}\n{{end}}",
                    network,
                ],
                stream=False,
            )
        except Exception:
            return None

        # `stdout` arrives as a list of lines with no terminators, so joining on "" would merge
        # every row into one unparseable line.
        for line in "\n".join(out.stdout).splitlines():  # type: ignore[union-attr]
            parts = line.split()
            if len(parts) == 2 and parts[1].split("/")[0] == address and parts[0] != "fm_nginx-proxy":
                return parts[0]
        return None

    def _explain_address_conflict(self, error: Exception) -> None:
        """Name the address and its holder when the proxy cannot take its pinned address."""
        if "address already in use" not in str(error).lower():
            return
        pinned = FMConfigManager.import_from_toml().network.proxy_ip
        if not pinned:
            return
        holder = self._container_on_address("fm-frontend-network", pinned)
        self.output.display_error(
            f"The global proxy's address {pinned} is held by {holder or 'another container'}. "
            f"Every site stays down until it is freed: restart that container, then run the command again."
        )

    def ensure_shared_networks(self) -> list[str]:
        """Create any shared network docker does not have yet. Returns the ones created.

        Both networks are INFRASTRUCTURE, not a side effect of a service running: every bench
        compose declares them `external`, so a missing one fails the bench's own `compose up`
        with "network fm-backend-network declared as external, but could not be found" rather
        than anything that names the real cause. `compose up` on the services stack only creates
        a network some starting service attaches to, and both database services ship switched
        off until a site needs one -- so on a host with no sites the backend network was never
        created, and the first `fm create` failed.

        The subnets come from `[network]`, which `configure_shared_networks` has already settled,
        so a network fm creates here occupies exactly the range the compose file declares.
        """
        fm_config = FMConfigManager.import_from_toml()
        existing = set(self.docker_client.network_ls())

        created: list[str] = []
        for key, name, cidr in (
            ("frontend-network", "fm-frontend-network", fm_config.network.subnet_cidr),
            ("backend-network", "fm-backend-network", fm_config.network.backend_subnet_cidr),
        ):
            if name in existing or not cidr:
                continue
            # The compose key, not the network name: compose matches this label against the key
            # the network is declared under, and refuses to start the stack when it disagrees.
            if self.docker_client.network_create(name, cidr, labels={"com.docker.compose.network": key}):
                created.append(name)
        return created

    def create(self, backup: bool = False, clean_install: bool = True):
        self._refuse_if_datadir_parked()
        envs = {
            "mariadb": {
                "MYSQL_ROOT_PASSWORD_FILE": "/run/secrets/db_root_password",
                "MYSQL_DATABASE": "root",
                "MYSQL_USER": "admin",
                "MYSQL_PASSWORD_FILE": "/run/secrets/db_password",
            },
        }
        current_system = platform.system()
        inputs: dict[str, Any] = {"environment": envs}
        try:
            user = {
                "mariadb": {
                    "uid": os.getuid(),
                    "gid": os.getgid(),
                },
                "postgres": {
                    "uid": os.getuid(),
                    "gid": os.getgid(),
                },
            }

            if not current_system == "Darwin":
                user["nginx-proxy"] = {
                    "uid": os.getuid(),
                    "gid": get_unix_groups()["docker"],
                }

            inputs["user"] = user
        except KeyError:
            raise ServicesException(
                "docker group not found in system. Please add docker group to the system and current user to the docker group.",
            )

        if backup and self.path.exists():
            backup_path: Path = CLI_DIR / "backups"
            backup_path.mkdir(parents=True, exist_ok=True)
            current_time = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            backup_dir_name = f"services_{current_time}"
            self.path.rename(backup_path / backup_dir_name)

        if self.path.exists():
            shutil.rmtree(self.path)

        self.path.mkdir(parents=True, exist_ok=True)

        dirs_to_create = [
            "mariadb/conf",
            "mariadb/logs",
            "nginx-proxy/dhparam",
            "nginx-proxy/certs",
            "nginx-proxy/confd",
            "nginx-proxy/htpasswd",
            "nginx-proxy/vhostd",
            "nginx-proxy/fmd",
            "nginx-proxy/html",
            "nginx-proxy/logs",
            "nginx-proxy/run",
            "nginx-proxy/ssl",
            "nginx-proxy/cache",
            "secrets",
        ]

        self.generate_compose(inputs)

        self.configure_shared_networks()

        if current_system == "Darwin":
            self.compose_file_manager.remove_container_user("nginx-proxy")
            self.compose_file_manager.remove_container_user("mariadb")
            self.compose_file_manager.remove_container_user("postgres")
        else:
            dirs_to_create.append("mariadb/data")
            dirs_to_create.append("postgres/data")

        for folder in dirs_to_create:
            temp_dir = self.path / folder
            try:
                temp_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                raise ServicesNotCreated(
                    f"Failed to create global services required dir {temp_dir.absolute()}: {e}"
                ) from e

        db_password_path = self.path / "secrets" / "db_password.txt"
        db_root_password_path = self.path / "secrets" / "db_root_password.txt"
        postgres_root_password_path = self.path / "secrets" / "postgres_root_password.txt"

        # 0600 and a 0700 directory: these are the database ROOT passwords, and `write_text`
        # left them at the process umask -- 0644 on every host checked, so any other user on a
        # shared machine could read them. `write_text_atomic` chmods the temp file BEFORE the
        # secret is written into it, so there is no window where the value sits readable.
        # Compose reads them as the invoking user, so tightening costs the containers nothing.
        secrets_dir = self.path / "secrets"
        secrets_dir.mkdir(parents=True, exist_ok=True)
        secrets_dir.chmod(0o700)
        write_text_atomic(db_password_path, random_password_generate(password_length=16, symbols=True), mode=0o600)
        write_text_atomic(
            db_root_password_path, random_password_generate(password_length=24, symbols=True), mode=0o600
        )
        # Minted even when no site uses postgres yet: compose has to resolve every declared secret
        # to parse the file at all, profile-disabled service or not, and a host that later creates
        # a postgres site must not need its services rebuilt to get one. No symbols: the value
        # reaches psql through PGPASSWORD and a connection URI in other tools, where several
        # punctuation characters need escaping that nothing here would do.
        write_text_atomic(
            postgres_root_password_path, random_password_generate(password_length=24, symbols=False), mode=0o600
        )

        mariadb_conf = self.path / "mariadb/conf"
        mariadb_conf = str(mariadb_conf.absolute())
        # Fetched here, not left to the container start: this copy runs a throwaway container
        # BEFORE the pull step below, and container starts no longer fall back to the registry,
        # so on a host with no images `fmx list` died with "Unable to find image locally" and
        # took the half-made ~/frappe down with it. A first install is one of the moments fmx
        # legitimately fetches; it says so rather than doing it through a default.
        if not self.docker_client.image_exists(MARIADB_IMAGE):
            self.output.change_head(f"Fetching {MARIADB_IMAGE}")
            self.output.live_lines(
                cast("Iterator[tuple[str, bytes]]", self.docker_client.pull(MARIADB_IMAGE, stream=True)),
                padding=(0, 0, 0, 2),
                line_filters=DOCKER_LINE_NOISE,
            )
        host_run_cp(
            image=MARIADB_IMAGE,
            source="/etc/mysql/.",
            destination=mariadb_conf,
            docker=self.docker_client,
        )

        self.set_frappe_headers_conf()
        self.set_forwarded_trust_conf()
        self.set_fm_dropins_conf()
        self.apply_proxy_ports()
        self.apply_forwarded_trust_env()

        self.compose_file_manager.set_secret_file_path("db_password", str(db_password_path.absolute()))
        self.compose_file_manager.set_secret_file_path("db_root_password", str(db_root_password_path.absolute()))
        self.compose_file_manager.set_secret_file_path(
            "postgres_root_password", str(postgres_root_password_path.absolute())
        )
        self.compose_file_manager.write_to_file()

        if clean_install:
            self.docker_client.compose.down(remove_orphans=True, timeout=10, volumes=True, stream=False)

    def exists(self):
        return (self.path / "docker-compose.yml").exists()

    def generate_compose(self, inputs: dict):
        try:
            environments = inputs.get("environment")
            labels = inputs.get("labels")
            users = None

            if "user" in inputs:
                users = {}
                for container_name, user_data in inputs["user"].items():
                    users[container_name] = (user_data["uid"], user_data["gid"])

            cf = self.compose_file_manager
            if environments:
                cf.with_envs(environments)
            if labels:
                cf.with_labels(labels)
            if users:
                cf.with_users(users)

            if environments or labels or users:
                cf.commit()

        except Exception as e:
            raise ServicesNotCreated(f"Not able to generate global services compose file: {e}") from e

    def shell(self, container: str, user: str | None = None):
        self.output.stop()
        shell_path = "/bin/bash"
        try:
            if user:
                self.docker_client.compose.exec(container, user=user, command=shell_path, capture_output=False)
            else:
                self.docker_client.compose.exec(container, command=shell_path, capture_output=False)
        except DockerException as e:
            # `fm shell` for a bench execs into the container and propagates its status; the global
            # shell must agree, otherwise a script cannot tell a failed command from a clean exit.
            self.output.info(f"Shell exited with code {e.output.exit_code}")
            raise typer.Exit(e.output.exit_code) from e

    def remove_itself(self):
        """Undo a first install: its containers, volumes, the networks IT created, and the record.

        Directory-only rollback is worse than none. It leaves containers and networks behind that
        no config on disk describes, so the next attempt collides with objects fm no longer knows
        it made. Only networks absent before this run are removed: the shared names are the same
        on a host that already had a working install, and removing one under a live bench would
        take it down. The `[network]` table goes too, or a subnet recorded by the failed run is
        replayed by every attempt after it.
        """
        try:
            self.docker_client.compose.down(remove_orphans=True, volumes=True, timeout=10, stream=False)
        except Exception:
            # Best effort: the compose file may never have been written, or be the very thing
            # docker refused to parse. The directory still has to go.
            pass

        for network in set(self.docker_client.network_ls()) - getattr(self, "_networks_before_install", set()):
            if network.startswith("fm-") or network.startswith("fm__"):
                self.docker_client.network_rm(network)

        if self.path.exists():
            shutil.rmtree(self.path)

        if getattr(self, "_created_this_run", False):
            fm_config = FMConfigManager.import_from_toml()
            fm_config.network.subnet_cidr = None
            fm_config.network.proxy_ip = None
            fm_config.network.backend_subnet_cidr = None
            fm_config.export_to_toml()

    def is_service_running(self, service: str) -> bool:
        """Check if a service is running."""
        all_statuses = self.docker_client.compose.get_all_services_status()
        containers = self.compose_file_manager.get_container_names()
        service_container = containers.get(service)

        for status in all_statuses:
            if status.get("Name") == service_container:
                return status.get("State") == "running"
        return False

    def start_service(self, services: list[str] | None = None, force_recreate: bool = False):
        self._refuse_if_datadir_parked(services)
        services = services or []
        # Before the proxy reads conf.d, not after: a vhost written afterwards needs an extra
        # reload, and a missing one would already have served 503 in the meantime.
        self.reconcile_standalone_vhosts()
        # Before the up: docker gives the first free address to whatever joins first, so a proxy
        # that was down for a moment loses its pinned address to a bench container and then
        # refuses to start, taking every site on the host down.
        displaced = self.free_pinned_proxy_address()
        try:
            self.docker_client.compose.up(
                services=services,
                detach=True,
                pull="never",
                force_recreate=force_recreate,
            )
        except Exception as e:
            self._explain_address_conflict(e)
            raise
        finally:
            # After the up either way: a failed start must not leave a bench container off the
            # shared network, which would break it far worse than the address clash did.
            self.reattach_to_frontend(displaced)
        # Compose marks a container "running" the moment its entrypoint execs, well before
        # mariadb/postgres actually answers a client (crash recovery / MARIADB_AUTO_UPGRADE), so
        # a crash-looping database passes the `up` above happily. `services=[]` means "started
        # everything" to docker (and to the `up` call above), so re-derive the active set the
        # same way `wait_for_database_services(None)` already does instead of waiting on
        # nothing; a non-database service (nginx-proxy) has no equivalent answer here and this
        # is a no-op for it.
        self.wait_for_database_services(services=services or None)

    def stop_service(self, services: list[str] | None = None, timeout: int = 10):
        services = services or []
        self.docker_client.compose.stop(services=services, timeout=timeout)

    def restart_service(self, services: list[str] | None = None, force_recreate: bool = False):
        self._refuse_if_datadir_parked(services)
        services = services or []
        if force_recreate:
            # Same call shape as the proxy recreate in `services ports`: a restart alone never
            # picks up a compose-file change (an edited port, a pulled image under the same tag),
            # only a recreate does. `pull="never"` after the guarded pull: the tag this recreate
            # is meant to pick up was already fetched (by whoever pulled it), so this needs no
            # registry of its own -- and a digest-pinned engine's bytes can be local under that
            # tag only (`_pull_missing_images`), which a blind `pull="missing"` fails against air-gapped.
            self._pull_missing_images(services)
            self.docker_client.compose.up(services=services, detach=True, force_recreate=True, pull="never", stream=False)
        else:
            self.docker_client.compose.restart(services=services)
        # See start_service's own comment: a restart answers no sooner than a fresh start does,
        # and "apply a config change" (e.g. after `fm services trusted-proxies set`) is exactly
        # when an operator runs this.
        self.wait_for_database_services(services=services or None)
