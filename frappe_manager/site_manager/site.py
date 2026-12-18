import contextlib
import json
import re
import shutil
import time
from collections.abc import Iterator, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import tomlkit

from frappe_manager import (
    CLI_BENCH_CONFIG_FILE_NAME,
    CLI_BENCHES_DIRECTORY,
    SiteServicesEnum,
)
from frappe_manager.docker import DOCKER_LINE_NOISE, ComposeFile, DockerClient
from frappe_manager.logger import get_logger, set_context
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.output_manager import blocks
from frappe_manager.services_manager.proxy_dropins import ProxyDropins
from frappe_manager.services_manager.proxy_failover import upstream_retry_conf
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.site_manager.bench_config import (
    UPLOAD_LIMIT_RE,
    AuthConfig,
    BenchConfig,
    BenchRuntime,
    DatabaseConfig,
    DatabaseEngine,
    FMBenchEnvType,
    read_default_site,
    read_sites_on_disk,
    resolve_primary_site,
)
from frappe_manager.site_manager.exceptions import (
    BenchException,
    BenchRemoveDirectoryError,
    BenchServiceNotRunning,
)
from frappe_manager.site_manager.modules.bench_admin_tools import BenchAdminTools
from frappe_manager.site_manager.modules.bench_app import BenchAppManager
from frappe_manager.site_manager.modules.bench_database import BenchDatabase
from frappe_manager.site_manager.modules.bench_devtools import BenchDevTools, CodeEditor
from frappe_manager.site_manager.modules.bench_docker import BenchDockerOps
from frappe_manager.site_manager.modules.bench_info import BenchInfo
from frappe_manager.site_manager.modules.bench_orchestrator import BenchOrchestrator
from frappe_manager.site_manager.modules.bench_site import BenchSiteManager
from frappe_manager.site_manager.modules.bench_ssl import BenchSSL
from frappe_manager.site_manager.modules.bench_supervisor import BenchSupervisor
from frappe_manager.site_manager.modules.bench_workers import BenchWorkerCoordinator, BenchWorkers
from frappe_manager.site_manager.modules.db_tls import remove_site_tls
from frappe_manager.site_manager.modules.upload_limit import (
    claim_foreign_upload_limit,
    domains_needing_upload_limit,
    upload_limit_conf,
)
from frappe_manager.ssl_manager.certificate import SSLCertificate
from frappe_manager.ssl_manager.certificate_link_manager import CertificateLinkManager
from frappe_manager.ssl_manager.letsencrypt_certificate import CERTIFICATE_ADAPTER
from frappe_manager.ssl_manager.nginx_controller import NginxController
from frappe_manager.ssl_manager.proxy_conf import hsts_conf
from frappe_manager.ssl_manager.proxy_storage import ProxyStoragePaths
from frappe_manager.ssl_manager.service_factory import create_certificate_service
from frappe_manager.ssl_manager.ssl_certificate_manager import SSLCertificateManager
from frappe_manager.ssl_manager.storage_config import SSLStorageConfig
from frappe_manager.utils.helpers import (
    get_container_name_prefix,
    save_dict_to_file,
)
from frappe_manager.utils.site import domain_level, host_bench_dir

# `update_upload_limit` guards itself because it has callers of its own, and `fm update`'s planning
# phase validates with the SAME regex up front: a format error raised from inside the method lands
# mid-decision-table, after an --environment change in the same invocation has already recreated the
# frappe container, and exits before the terminal save.


# fm has only ever rendered this file (flat or per-site) as exactly one `client_max_body_size`
# directive and nothing else, so this shape -- not a marker -- is what the `ensure_fm_nginx_confs`
# sweep uses to tell an on-disk copy is fm's to remove. A marker would miss every flat
# `custom/upload-limit.conf` already on disk from before per-site rendering existed.
_UPLOAD_LIMIT_CONF_RE = re.compile(r"^client_max_body_size[ \t]+\S+;[ \t]*\n?$")


def _is_fm_upload_limit_conf(text: str) -> bool:
    return bool(_UPLOAD_LIMIT_CONF_RE.fullmatch(text))


@dataclass(frozen=True)
class SiteSchema:
    """What a destructive command needs to know about ONE site.

    Read from `sites/<site>/site_config.json` on disk, not from `bench_config.toml`. The filesystem
    is the better source here for two reasons. It is the only map from a bench to the schemas it
    owns, because a schema name is minted at create as `fm_<site>_<hex>` and written nowhere else.
    And delete's job is cleaning up what exists, which is exactly the situation where the config may
    be missing or stale.
    """

    site: str
    schema: str | None
    """`db_name`, or None when the site config is missing, unparseable, or has no `db_name`."""
    external_host: str | None
    """None means fm's own database server, which fm may drop. A host means a server fm does
    not own, whose schema is never dropped and never asked about."""
    engine: DatabaseEngine = DatabaseEngine.mariadb
    """Which of fm's own servers this schema lives on when `external_host` is None. Meaningless
    for an external site, whose schema fm never touches regardless of engine."""
    absent: bool = False
    """True when `sites/<site>/site_config.json` does not exist at all.

    Different from :attr:`unreadable`, and the difference decides whether removal may proceed. A
    file that exists and cannot be parsed may name a schema still sitting in mariadb, so fm must
    not destroy it. A file that does not exist names nothing: there is no record to preserve and no
    directory to keep, so blocking buys nothing and only makes a `[sites]` entry with no site
    permanently unremovable."""

    @property
    def droppable(self) -> bool:
        """True when this is a schema fm minted and can therefore remove."""
        return self.schema is not None and self.external_host is None

    @property
    def unreadable(self) -> bool:
        """True when fm cannot tell what schema this site uses AND a file might have said.

        Neither dropped nor deliberately left, so it BLOCKS removal of the bench directory: that
        directory may hold the only record of a schema still present on the server. An ABSENT
        site config is excluded, because there is no such record to lose.
        """
        return self.schema is None and not self.absent


def _drop_statements(schema: str, engine: "DatabaseEngine", user: str | None = None) -> list[str]:
    """The exact SQL that drops `schema` (and its user) on `engine`, indented for a printed plan.

    One place for both the whole-bench orphan report and the per-site unmanaged-directory
    warning, so the two can never recommend different statements for the same engine. `user`
    defaults to `schema`: fm's own minted schemas always use the same string for both, and that
    is the only case `orphaned_database_error` ever had to cover before a site fm never recorded
    needed its own (possibly different, per Frappe v16's `db_user`) statement too.
    """
    user = user or schema
    if engine is DatabaseEngine.postgres:
        # `DROP OWNED BY` is not optional and is why this is three statements, not two:
        # postgres refuses to drop a role that still owns an object or holds a grant, and
        # it only affects the database it runs in, so it is repeated per database exactly
        # as `PostgresManager.remove_user` loops them.
        return [
            f'    DROP DATABASE IF EXISTS "{schema}" WITH (FORCE);',
            f'    DROP OWNED BY "{user}" CASCADE;   -- in EVERY remaining database',
            f'    DROP ROLE IF EXISTS "{user}";',
        ]
    return [
        f"    DROP DATABASE IF EXISTS `{schema}`;",
        f"    DROP USER IF EXISTS '{user}'@'%';",
    ]


def orphaned_database_error(bench: "Bench", outstanding: "list[tuple[SiteSchema, str]]") -> BenchException:
    """The refusal raised when a site's schema could not be accounted for.

    Removing the bench directory destroys `bench_config.toml` and every
    `sites/<site>/site_config.json`, which hold the only record of those schemas and their
    passwords, so a schema left behind on the server can afterwards only be found by hand. The
    directory stays put and the operator is handed the statements that finish the job.

    With N sites this is also the partial-failure report: sites 1 and 2 may have dropped cleanly
    while site 3 failed, and the directory must survive for site 3's sake alone.
    """
    lines = [
        f"Database deletion failed for {len(outstanding)} of {len(bench.site_schemas())} site(s).",
        "",
        f"The bench directory was kept at {bench.path}: it carries the only record of these schemas,",
        "so removing it now would leave databases behind that nothing points at.",
        "",
    ]

    for entry, why in outstanding:
        lines.append(f"  {entry.site}: {why}")
        if entry.schema:
            lines += _drop_statements(entry.schema, entry.engine)
        else:
            # `bench.path` is the BENCH directory; the `sites/<X>/` segment inside it is the SITE.
            lines.append(f"    schema name unreadable; find it in {bench.sites_dir / entry.site / 'site_config.json'}")

    lines += [
        "",
        "Drop them by hand, then delete the bench again:",
        f"  fmx delete {bench.name} --yes --no-delete-fm-managed-db",
    ]

    return BenchException(bench.name, message="\n".join(lines))


class Bench:
    def __init__(
        self,
        path: Path,
        name: str,
        bench_config: BenchConfig,
        compose_file_manager: ComposeFile,
        docker_client: DockerClient,
        services: ServicesManager,
        start_workers_if_stopped: bool = False,
        start_admin_tools_if_stopped: bool = False,
        verbose: bool = False,
        output_handler: OutputHandler | None = None,
    ) -> None:
        self.path = path
        self.name = name
        self.output = output_handler or get_global_output_handler()
        self.services = services
        self.backup_path = self.path / "backups"
        self.bench_config: BenchConfig = bench_config
        self.logger = get_logger(component="bench")

        self.compose_file_manager = compose_file_manager
        self.docker_client = docker_client

        self.docker_ops = BenchDockerOps(
            docker_client=docker_client,
            compose_file_manager=compose_file_manager,
            config=bench_config,
            path=path,
            output_handler=self.output,
        )
        self.supervisor = BenchSupervisor(
            docker_client=docker_client,
            config=bench_config,
            bench_name=name,
            output_handler=self.output,
        )

        self.bench_proxy_storage = ProxyStoragePaths("nginx", self.compose_file_manager)
        self.bench_nginx_controller = NginxController("nginx", self.compose_file_manager, self.docker_client)

        self.proxy_manager = type(
            "ProxyManager",
            (),
            {
                "dirs": self.bench_proxy_storage.dirs,
                "restart": self.bench_nginx_controller.restart,
                "reload": self.bench_nginx_controller.reload,
            },
        )()

        self.admin_tools = BenchAdminTools(self, self.proxy_manager, verbose=verbose, output_handler=self.output)

        global_proxy_storage = services.proxy_storage
        webroot_dir = self.bench_proxy_storage.dirs.html.host

        ssl_storage_config = SSLStorageConfig(
            ssl_dir=global_proxy_storage.dirs.ssl.host,
            ssl_dir_container=global_proxy_storage.dirs.ssl.container,
            certs_dir=global_proxy_storage.dirs.certs.host,
            certs_dir_container=global_proxy_storage.dirs.certs.container,
            vhostd_dir=global_proxy_storage.dirs.vhostd.host,
            webroot_dir=webroot_dir,
        )

        link_manager = CertificateLinkManager(ssl_storage_config)

        def certificate_service_factory(cert, storage_cfg, output_handler):
            # bench_config is what makes this bench's `[ssl.dns_providers]` reachable at
            # issuance and renewal; the standalone factory in commands/ssl/external_helpers.py has
            # no bench and correctly passes nothing.
            return create_certificate_service(cert, storage_cfg, output_handler, self.bench_config)

        self.certificate_manager = SSLCertificateManager(
            certificates=self.bench_config.ssl_certificates,
            service_factory=certificate_service_factory,
            link_manager=link_manager,
            nginx_controller=services.nginx_controller,
            storage_config=ssl_storage_config,
            config_save_callback=self.save_bench_config,
            output_handler=self.output,
            bench_config=self.bench_config,
        )

        self.ssl = BenchSSL(
            certificate_manager=self.certificate_manager,
            bench_name=name,
            is_service_running_fn=self._is_service_running,
        )

        self.devtools = BenchDevTools(
            docker_client=docker_client,
            compose_file_manager=compose_file_manager,
            bench_path=path,
            bench_name=name,
            is_running_fn=lambda: self.running,
            is_image_runtime_fn=lambda: self.bench_config.runtime == BenchRuntime.image,
            output_handler=self.output,
        )

        self.database = BenchDatabase(
            bench_name=name,
            bench_path=path,
            bench_config=bench_config,
            services=services,
            set_common_bench_config_fn=self.set_common_bench_config,
            output_handler=self.output,
        )

        self.site_manager = BenchSiteManager(
            bench_name=name,
            bench_path=path,
            docker_client=docker_client,
            bench_config=bench_config,
            services=services,
            compose_file_manager=compose_file_manager,
            output_handler=self.output,
        )

        self.app_manager = BenchAppManager(
            bench_name=name,
            bench_path=path,
            docker_client=docker_client,
            bench_config=bench_config,
            output_handler=self.output,
        )

        self.workers = BenchWorkers(self, not verbose, output_handler=self.output)

        self.info_display = BenchInfo(
            bench_name=name,
            bench_path=path,
            bench_config=bench_config,
            services=services,
            compose_file_manager=compose_file_manager,
            workers=self.workers,
            admin_tools=self.admin_tools,
            certificate_manager=self.certificate_manager,
            get_db_connection_info_fn=self.get_db_connection_info,
            has_certificate_fn=lambda: self.has_certificate(),
            is_running_fn=lambda: self.running,
            get_services_running_status_fn=self._get_services_running_status,
            unmanaged_site_dirs_fn=self.unmanaged_site_dirs,
            docker_client=docker_client,
            output_handler=self.output,
        )

        self.worker_coordinator = BenchWorkerCoordinator(
            bench_name=name,
            workers=self.workers,
            supervisor=self.supervisor,
            bench_path=self.path,
            restart_supervisor_service_fn=self.restart_supervisor_service,
            is_running_fn=lambda: self.running,
            docker_ops=self.docker_ops,
            output_handler=self.output,
        )

        self.orchestrator = BenchOrchestrator(bench=self, output_handler=self.output)

        # These are not checks: both reach `compose.up`, so constructing a Bench with one on
        # starts containers, silently. They were named `workers_check`/`admin_tools_check` and
        # defaulted on, which read as a no-op to every caller.
        if start_workers_if_stopped:
            self.ensure_workers_running_if_available()

        if start_admin_tools_if_stopped:
            self.ensure_admin_tools_running_if_available()

    @classmethod
    def get_object(
        cls,
        bench_name: str,
        services: ServicesManager,
        benches_path: Path = CLI_BENCHES_DIRECTORY,
        bench_config_file_name: str = CLI_BENCH_CONFIG_FILE_NAME,
        start_workers_if_stopped: bool = False,
        start_admin_tools_if_stopped: bool = False,
        verbose: bool = False,
        output_handler: OutputHandler | None = None,
    ) -> "Bench":
        # Same rule as the CLI's resolver: a bench name is taken as typed, and the `.localhost`
        # form is only a fallback for benches created before the bench name and the site name came
        # apart. Appending unconditionally here overrode whatever the resolver decided, so a bench
        # genuinely called `shop` could not be opened at all.
        bench_path = benches_path / bench_name
        if not bench_path.exists() and domain_level(bench_name) == 0:
            legacy_name = bench_name + ".localhost"
            legacy_path = benches_path / legacy_name
            if legacy_path.exists():
                bench_name, bench_path = legacy_name, legacy_path

        bench_config_path: Path = bench_path / bench_config_file_name
        if not bench_path.exists():
            from frappe_manager.site_manager.exceptions import BenchNotFoundError

            raise BenchNotFoundError(bench_name, bench_path)

        if not bench_config_path.exists():
            from frappe_manager.site_manager.exceptions import BenchConfigNotFoundError

            raise BenchConfigNotFoundError(bench_name, bench_config_path)

        compose_file_manager = ComposeFile(bench_path / "docker-compose.yml")
        docker_client = DockerClient(compose_file_path=bench_path / "docker-compose.yml", output=output_handler)

        bench_config: BenchConfig = BenchConfig.import_from_toml(bench_config_path)

        # Ambient logging context: every record from here on is bench-tagged.
        set_context(bench=bench_name)

        parms: dict[str, Any] = {
            "name": bench_name,
            "path": bench_path,
            "bench_config": bench_config,
            "compose_file_manager": compose_file_manager,
            "docker_client": docker_client,
            "services": services,
            "start_workers_if_stopped": start_workers_if_stopped,
            "start_admin_tools_if_stopped": start_admin_tools_if_stopped,
        }

        if output_handler is not None:
            parms["output_handler"] = output_handler

        return cls(**parms)

    def _is_service_running(self, service: str) -> bool:
        """Check if a specific service is running."""
        return self.docker_ops._is_service_running(service)

    @property
    def running(self) -> bool:
        """Check if all bench services are running."""
        return self.docker_ops.is_running()

    @property
    def site_name(self) -> str:
        """The Frappe site this bench acts on: the schema, the `sites/<name>/` directory, the
        `--site` argument.

        Delegates to `BenchConfig.primary_site`, which reads `[sites]`. It used to carry its own
        copy of that rule, and the copies drifted the moment the config learned to recognise the
        site named after the bench in its FQDN form: a two-site bench called `shop` resolved to
        `shop.localhost` there and refused here.

        `self.name` is the BENCH: its directory under `~/frappe/benches/`, its compose project, the
        address a user types. Reading the two from different places is what lets them differ.

        A bench with no config falls back to its own name. Not a compatibility branch for an old
        file shape: `Bench` objects are built mid-create, before the config is assembled, and during
        a migration part-way through writing the table.
        """
        config = getattr(self, "bench_config", None)
        sites = getattr(config, "sites", None) if config is not None else None
        # `path` is read the same guarded way as the config above it, and for the same reason: a
        # half-built `Bench` has neither, and this must answer rather than raise on the way to
        # being one.
        root = getattr(self, "path", None)
        resolved = resolve_primary_site(self.name, sites, read_default_site(root), read_sites_on_disk(root))
        if resolved is not None:
            return resolved
        # A bench-scoped command cannot proceed without knowing its site, and guessing would
        # silently target someone else's schema. The address form is what resolves it.
        known = ", ".join(sorted(sites or {}))
        raise BenchException(
            self.name,
            message=f"bench_config.toml records {len(sites or {})} sites ({known}) and none is named after "
            f"the bench, so fmx cannot tell which one this command means. Name the site explicitly as "
            f"{self.name}/<site>, or repair \\[sites] so one entry matches the bench.",
        )

    @property
    def primary_domain(self) -> str:
        """The hostname this bench's primary site is served on: nginx, certificates, `Host:`.

        The SITE's name, not the bench's. A site is a Frappe schema addressed by hostname, so the
        two are the same string, and a bench called `shop` serves `shop.localhost`: returning
        `self.name` here would put an unroutable host into `VIRTUAL_HOST`, a certificate subject
        nothing resolves, and a `Host:` header the readiness probe cannot match.
        """
        return self.site_name

    @property
    def domains(self) -> list[str]:
        """Every hostname this bench serves, primary site first.

        Delegates rather than composing `primary_domain` with the alias list, because that made
        ENUMERATION depend on SELECTION. `resolve_primary_site` draws that line explicitly: routing
        has to publish every site of a bench whose primary is ambiguous, and only a caller asking
        "which site does this bench-scoped command mean" is allowed to fail. Building this list from
        `primary_domain` broke the rule twice over: it omitted every non-primary site's domain on a
        bench that resolves fine, and it raised outright on one that does not.

        Both consumers are enumeration. Worker `extra_hosts` is the `/etc/hosts` override that lets
        a background job reach a site over HTTP, and the vhostd files cap uploads per domain, so a
        missing entry means a second site unreachable from a worker and pinned to nginx-proxy's 1M
        default no matter what `upload_limit` says.
        """
        return self.bench_config.domains

    def _get_services_running_status(self) -> dict:
        """Get the running status of all services."""
        return self.docker_ops.get_services_running_status()

    def sync_bench_config_configuration(self):
        extra = {"operation": "config_sync_bench_config", "bench_name": self.name}
        self.logger.debug(f"Syncing bench config configuration: {self.name}", extra_fields=extra)
        try:
            self.set_common_bench_config({"developer_mode": self.bench_config.developer_mode})

            certificate_updated = self.update_certificate(
                self.bench_config.get_primary_certificate(),
                raise_error=False,
            )
            if certificate_updated:
                self.output.effect("Updated certificate")

            if self.bench_config.admin_tools:
                # "Enabled" only when it was not enabled before. The re-apply branch rewrites the
                # config of tools that were already running, which is not an enable.
                if not self.admin_tools.compose_file_manager.compose_path.exists():
                    self.sync_admin_tools_compose()
                    self.output.effect("Enabled Admin-tools")
                else:
                    self.admin_tools.enable(force_configure=True)
                    self.output.info("Re-applied admin-tools configuration")

            elif self.admin_tools.compose_file_manager.compose_path.exists():
                self.admin_tools.disable()
                self.output.effect("Disabled Admin-tools")

            self.output.change_head("Restarting frappe server")
            self.restart_supervisor_service("frappe")
            self.output.effect("Restarted frappe server")
            self.logger.info(f"Bench config synchronized: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to sync bench config: {self.name}", extra_fields=extra)
            raise

    def save_bench_config(self, print_message: bool = True) -> bool:
        """Persist bench_config.toml. Returns whether the file changed.

        `fm start` calls this unconditionally at the end of every run, and on a healthy bench
        nothing differs, so the message is gated on a real write: announcing a save that did not
        happen sends anyone debugging a config problem after the wrong thing.
        """
        extra = {"operation": "config_save_bench_config", "bench_name": self.name, "print_message": print_message}
        self.logger.debug(f"Saving bench config: {self.name}", extra_fields=extra)
        try:
            changed = self.bench_config.export_to_toml(self.bench_config.root_path)
            if changed and print_message:
                # No logger.info beside it: the FileSink already writes every info call into fm.log,
                # so the pair put the same sentence in the same file twice.
                self.output.info("Saved bench config")
            elif changed:
                # The four callers passing print_message=False have no print for the sink to
                # mirror, so without this their saves leave no trace in the file at all.
                self.logger.info(f"Bench config saved: {self.name}", extra_fields=extra)
            return changed
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to save bench config: {self.name}", extra_fields=extra)
            raise

    @property
    def exists(self):
        return self.path.exists()

    def create(
        self,
        bench_only: bool = False,
        remove_on_failure: bool = False,
        skip_version_check: bool = False,
        drop_provisioned_db: bool | None = None,
    ):
        """
        Create this bench.

        Args:
            bench_only: If True, build the bench and stop: no site is created in it. Sites are added
                afterwards with `fm create BENCH/SITE`.
            remove_on_failure: If True, a failed create removes the bench directory and its
                containers without prompting, interactively or not, instead of asking or declining.
                Never touches a schema on an external database host; see `BenchOrchestrator.create_bench`.

        Returns:
            None
        """
        extra = {"operation": "bench_create", "bench_name": self.name, "bench_only": bench_only}
        self.logger.debug(f"Starting bench creation: {self.name}", extra_fields=extra)
        try:
            self.orchestrator.create_bench(
                bench_only,
                remove_on_failure=remove_on_failure,
                skip_version_check=skip_version_check,
                drop_provisioned_db=drop_provisioned_db,
            )
            self.logger.info(f"Bench created successfully: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to create bench: {self.name}", extra_fields=extra)
            raise

    def set_common_bench_config(self, config: dict):
        """
        Sets the values in the common_site_config.json file.

        Args:
            config (dict): A dictionary containing the key-value pairs
        """
        extra = {"operation": "config_set_common", "bench_name": self.name, "config_keys": list(config.keys())}
        self.logger.debug(f"Setting common bench configuration: {self.name}", extra_fields=extra)
        try:
            common_bench_config_path = host_bench_dir(self.path) / "sites/common_site_config.json"
            if not common_bench_config_path.exists():
                raise BenchException(self.name, message=f"File not found {common_bench_config_path.name}.")

            save_dict_to_file(config, common_bench_config_path)
            self.logger.info(f"Common bench configuration set: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to set common bench configuration: {self.name}", extra_fields=extra)
            raise

    def set_bench_site_config(self, site: str, config: dict):
        """Merge key-value pairs into ``sites/<site>/site_config.json``.

        The site is named by the caller, never defaulted: a bench can serve several, each with
        its own schema and its own config file, so "the site" is a question only the caller can
        answer. Deploy-time merges apply to every site; a certificate's host_name applies to the
        one site that certificate is for.
        """
        site_config_path = host_bench_dir(self.path) / "sites" / site / "site_config.json"
        if not site_config_path.exists():
            raise BenchException(self.name, message=f"File not found {site_config_path.name}.")
        save_dict_to_file(config, site_config_path)

    def create_bench_site_config(self, config: dict, site: str | None = None):
        """Create `sites/<site>/site_config.json` from the host, before anything connects.

        The external flow must write this file BEFORE `new-site` or any provisioning runs:
        TLS has no CLI flag and this is the only per-site config source Frappe reads. Frappe's
        `make_site_config` writes the file only when it does not exist and `make_conf` re-inits
        the site afterwards, so a file fm wrote first survives untouched and is what the rest of
        `new-site` reads. Unlike `set_bench_site_config` this creates the directory and the file.

        `site` defaults to the bench's own; `BenchOrchestrator._external_database_gate` passes the
        site being added when it is adding one to a bench that already exists.
        """
        site = site or self.site_name
        site_dir = host_bench_dir(self.path) / "sites" / site
        site_dir.mkdir(parents=True, exist_ok=True)
        site_config_path = site_dir / "site_config.json"
        # save_dict_to_file merges, so it reads the file before writing and cannot create one.
        # Every other caller edits a file Frappe already wrote; this is the first write.
        if not site_config_path.exists():
            site_config_path.write_text("{}")
        save_dict_to_file(config, site_config_path)
        # The only marker was a change_head, which erases itself: this file carries the site's
        # database and TLS settings, so a plain run left no trace it had been written.
        self.output.info(f"Wrote sites/{site}/site_config.json ({len(config)} key(s))")

    def get_common_bench_config(self):
        return self.info_display.get_common_config()

    def get_bench_site_config(self, site: str | None = None):
        """One site's ``site_config.json``. None means the bench's own, which is not the same thing
        on a bench serving several: a caller acting on a named site has to pass it."""
        return self.info_display.get_site_config(site)

    def generate_compose(self, inputs: dict) -> None:
        """
        Generates the compose file for the site based on the given inputs.

        Args:
            inputs (dict): A dictionary containing the inputs for generating the compose file.

        Returns:
            None
        """
        self.docker_ops.generate_compose(inputs)
        # Compose generation is the event where fm materializes network
        # topology into bench config (extra_hosts carries the proxy IP from
        # the same frontend network); refresh the fm-managed bench nginx confs
        # (real client IP restoration) in the same breath.
        self.ensure_fm_nginx_confs()

    def sync_bench_common_site_config(self):
        """
        Syncs `common_site_config.json` with this bench's redis wiring and container prefix.

        The database endpoint is not written here: it is per site and lives in
        `sites/<site>/site_config.json`, while redis is per bench and stays in the common file.
        """
        self.database.sync_common_site_config()

    def create_compose_dirs(self, copy_runtimes: bool = True) -> bool:
        return self.docker_ops.create_compose_dirs(copy_runtimes=copy_runtimes)

    def ensure_nginx_conf_seeded(self) -> None:
        """Re-seed the bench's nginx config from the image when the base config is missing.

        `create_compose_dirs` runs only at bench creation, so a bench created while the seeding
        was guarded on `conf/` existing (rather than on the `nginx.conf` marker file) is stuck
        with fm's two overlay files and none of the image's base config: nginx exits with
        `/etc/nginx/nginx.conf: No such file or directory` and the site serves 503 forever,
        because nothing a user runs re-seeds it. Do it here instead, on the way into a start,
        while the bench directory exists but no container has come up yet.

        The marker check keeps a healthy bench completely untouched, and the seeding itself only
        fills gaps, so a hand-tuned conf is never overwritten. Runtimes are deliberately not
        re-copied: `.uv`/`.fnm` are materialized at creation and image-runtime benches keep them
        inside the image on purpose, so `copy_runtimes=True` would mean a `docker run` and a
        multi-hundred-megabyte copy out of the frappe image on every start.

        Healing is best effort: a bench that cannot be repaired is still started, but the failure
        is surfaced as a warning rather than swallowed.
        """
        if (self.path / "configs" / "nginx" / "conf" / "nginx.conf").exists():
            return

        extra = {"operation": "nginx_conf_reseed", "bench_name": self.name}
        self.logger.debug(f"Re-seeding missing nginx conf for bench: {self.name}", extra_fields=extra)
        try:
            self.create_compose_dirs(copy_runtimes=False)
            self.logger.info(f"Re-seeded nginx conf for bench: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.warning(f"Failed to re-seed nginx conf for bench: {self.name}", extra_fields=extra)
            self.output.warning(
                f"Could not repair bench nginx config ({e!s}); nginx will fail to start without "
                "configs/nginx/conf/nginx.conf"
            )

    def ensure_sites_assets_symlink(self) -> None:
        """Re-heal the image bench's `sites/assets -> CONTAINER_BENCH_DIR/assets` symlink on the
        way into a start.

        `generate_compose`/`render_image_compose` already ensure this symlink on every write of
        the image compose, but a bench whose compose has not been regenerated since the
        whole-sites layout landed never reaches either path on a plain `fmx start` -- this is the
        same healer slot `ensure_nginx_conf_seeded` uses, for the asset link instead of the base
        nginx config. No-op on mount runtime (`BenchDockerOps.ensure_sites_assets_symlink`).

        Best effort: a start must still proceed if the link cannot be made, with the failure
        surfaced as a warning rather than swallowed.
        """
        extra = {"operation": "sites_assets_symlink", "bench_name": self.name}
        try:
            self.docker_ops.ensure_sites_assets_symlink()
        except Exception as e:
            extra["error"] = str(e)
            self.logger.warning(f"Failed to ensure sites/assets symlink for bench: {self.name}", extra_fields=extra)
            self.output.warning(
                f"Could not ensure the sites/assets symlink ({e!s}); the desk may serve with no "
                "CSS/JS until this is fixed"
            )

    def start(self):
        """
        Start what is stopped, from the files as they are, and nothing else.
        """
        extra = {"operation": "bench_start", "bench_name": self.name}
        self.logger.debug(f"Starting bench: {self.name}", extra_fields=extra)
        try:
            self.ensure_nginx_conf_seeded()
            self.ensure_sites_assets_symlink()
            # The fm-managed overlay (real-ip, auth) is written by generate_compose, so a
            # bench whose compose has not been regenerated since that landed never receives
            # it. Without real-ip.conf every request reaches the app carrying the global
            # proxy's own address, so frappe's request_ip, its per-IP rate limiting and the
            # Activity Log see one IP for the entire internet. Writing before start_bench is
            # deliberate: nginx must find the include when it boots. Best effort like the
            # seeding above, and surfaced rather than swallowed.
            try:
                self.ensure_fm_nginx_confs(reload=False)
                # The proxy vhost entry is the other half, and it is the binding one: a bench with
                # no entry gets the proxy's 1M default and answers 413 however permissive its own
                # nginx conf is, no HSTS override strips the bench's own hardcoded header (see
                # `hsts_conf`, written via `ProxyDropins`), and a connect failure on a removed
                # peer hangs for nginx's 60s default instead of retrying (see `upstream_retry_conf`).
                # Existing benches have none of this at all, so this is what heals them without a
                # migration. All three run unconditionally (never short-circuited by each other) so
                # that a change to just one is not missed; reload only when something actually
                # changed, because the proxy is shared by every bench.
                upload_limit_changed = self.apply_upload_limit()
                hsts_changed = self.apply_hsts()
                retry_changed = self.apply_proxy_retry()
                if (upload_limit_changed or hsts_changed or retry_changed) and self.services.is_service_running(
                    "nginx-proxy"
                ):
                    self.services.nginx_controller.reload()
            except Exception as e:
                self.logger.warning(f"Failed to refresh bench nginx overlay: {self.name}", extra_fields=extra)
                self.output.warning(
                    f"Could not refresh bench nginx config ({e!s}); real-client-IP restoration, "
                    "upload limit and HSTS may be stale until the next start"
                )
            self.orchestrator.start_bench()
            self.logger.info(f"Bench started successfully: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to start bench: {self.name}", extra_fields=extra)
            raise

    def frappe_logs_till_start(self):
        """
        Retrieves and prints the logs of the 'frappe' service until site supervisor starts.

        Args:
            status_msg (str, optional): Custom status message to display. Defaults to None.
        """
        return self.docker_ops.frappe_logs_till_start()

    def stop(self):
        """
        Stop the site by stopping the containers.

        Workers stop BEFORE bench services, not after: a worker is resumed (un-suspended) by
        the drain gate before this runs (`rq_suspended`'s flag must clear before containers
        stop, see `commands/stop.py`), so it is a live process still polling redis-queue for
        its next job. Killing redis-queue (one of the bench services) out from under that
        still-running worker, instead of SIGTERM-ing the worker's OWN container first, makes it
        crash on the lost connection rather than shut down gracefully -- and a worker that
        crashes instead of exiting cleanly never reaches RQ's own `rq:worker:<name>` deregistration,
        leaving a stale "busy" registration that outlives the process. The NEXT drain this bench
        runs (e.g. the very next `fmx restart`) then counts that ghost as still busy forever,
        since nothing will ever update it, and times out after the full `drain_timeout` every
        time until the registration's own TTL finally expires. Stopping workers first lets each
        one see its own SIGTERM while redis-queue is still up, so it deregisters and exits 0
        before its broker ever goes away -- the same dependency order `start_bench` already
        uses, just reversed.

        Returns:
            bool: True if the site is successfully stopped, False otherwise.
        """
        extra = {"operation": "bench_stop", "bench_name": self.name}
        self.logger.debug(f"Stopping bench: {self.name}", extra_fields=extra)
        try:
            if self.workers.compose_file_manager.exists():
                self.output.change_head("Stopping bench workers services", limit="10s each")
                self.workers.docker_client.compose.stop(services=[], timeout=10)
                self.output.effect("Stopped bench workers services")

            self.docker_ops.stop(timeout=10)

            if self.admin_tools.compose_file_manager.exists():
                self.output.change_head("Stopping bench admin tools services")
                self.admin_tools.stop()
                self.output.effect("Stopped bench admin tools services")

            self.logger.info(f"Bench stopped successfully: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to stop bench: {self.name}", extra_fields=extra)
            raise

    def _sweep_leftover_containers(self) -> None:
        """Remove any container still named after this bench, and refuse to continue if one survives.

        Docker's own list is the authority, so this reaches containers whose compose file is missing:
        a bench with no sites has no workers or admin-tools compose, and a partly created bench may
        have none at all. Without this the compose-file checks above silently skipped them.

        Raising rather than warning is the point. The caller's next act is to delete the directory,
        which is what makes a surviving container unreachable.
        """
        prefix = get_container_name_prefix(self.name)
        leftover = self.docker_client.container_names(prefix)
        if not leftover:
            return

        self.output.change_head("Removing containers left without a compose file")
        for container in leftover:
            try:
                self.docker_client.rm(container, force=True, volumes=True, stream=False)
            except Exception as e:
                self.logger.debug(f"Could not remove container {container}: {e}")

        still_there = self.docker_client.container_names(prefix)
        if still_there:
            names = "\n  ".join(still_there)
            raise BenchException(
                self.name,
                message=(
                    "These containers are still present and would be stranded by removing the bench "
                    f"directory:\n  {names}\n\n"
                    f"The directory was kept at {self.path}. Remove them, then delete the bench again:\n"
                    f"  docker rm -f -v {' '.join(still_there)}"
                ),
            )

        self.output.effect(f"Removed {len(leftover)} container(s) that had no compose file")

    def _sweep_leftover_volumes(self) -> None:
        """Remove any volume still named after this bench, and NAME the ones that survive.

        `compose down --volumes` removes a volume only while nothing holds it, and it reports a
        refusal as an ordinary progress line ("Resource is still in use") that the command then
        printed success over -- measured on a host where six of eight volume sets belonged to
        benches that no longer existed. Docker's own list is the authority here, as it is for
        containers, because a partly created bench may have no compose file to go through.

        A warning, not a raise: the bench itself is gone by the time anyone can act on this, and
        a leftover volume strands disk rather than a running container.
        """
        prefix = get_container_name_prefix(self.name)
        leftover = [name for name in self.docker_client.volume_ls() if name.startswith(f"{prefix}__")]
        if not leftover:
            return

        still_there = [name for name in leftover if not self.docker_client.volume_rm(name)]
        if not still_there:
            self.output.effect(f"Removed {len(leftover)} leftover volume(s)")
            return

        self.logger.warning(f"{self.name}: volumes left behind: {', '.join(still_there)}")
        self.output.warning(
            f"{len(still_there)} volume(s) could not be removed and are still using disk:\n"
            + "\n".join(f"  {name}" for name in still_there)
            + f"\n  Remove them once nothing holds them: docker volume rm {' '.join(still_there)}"
        )

    def _sweep_leftover_networks(self) -> None:
        """Remove any network still named after this bench. Docker's own list is the authority
        here too, for the same partly-created-bench reason as the sweeps above.

        `compose down` on the main project already removes `site-network` -- it is not external
        there, unlike on the workers/admin-tools projects that merely attach to it -- so this is
        a backstop for the two cases that skip it: a partly created bench with no compose file to
        run down on at all, and a down that started but failed before reaching network teardown.
        Left alone, the network keeps holding a subnet from the daemon's pool, which is what later
        makes `fm create` die on "Pool overlaps with other one on this address space".

        A warning, not a raise: by here `_sweep_leftover_containers` has already confirmed none of
        THIS bench's own containers survive, so a refusal means something outside this bench holds
        it (another project's endpoint, a stale one docker never cleaned up) -- worth saying
        loudly, not worth blocking this bench's own teardown over.
        """
        prefix = get_container_name_prefix(self.name)
        leftover = [name for name in self.docker_client.network_ls() if name.startswith(f"{prefix}__")]
        if not leftover:
            return

        still_there = [name for name in leftover if not self.docker_client.network_rm(name)]
        if not still_there:
            self.output.effect(f"Removed {len(leftover)} leftover network(s)")
            return

        self.logger.warning(f"{self.name}: networks left behind: {', '.join(still_there)}")
        self.output.warning(
            f"{len(still_there)} network(s) could not be removed and are still holding a subnet:\n"
            + "\n".join(f"  {name}" for name in still_there)
            + f"\n  Remove them once nothing is attached: docker network rm {' '.join(still_there)}"
        )

    def remove_containers_and_dirs(self):
        """Remove this bench's containers, then its directory.

        The directory goes only once NO container of this bench is left, for the same reason the
        schema gate exists: the directory holds the compose files that are docker's only link back
        to these containers from fm's side, so deleting it while a container survives strands that
        container forever.

        Each compose file is removed through compose when it is present, which is what handles
        volumes and networks properly. Whether a compose FILE exists used to decide whether the
        containers were removed at all, and the directory was deleted regardless: a bench whose
        workers or admin-tools compose was missing warned "Skipping containers removal", then had
        its directory deleted, and its containers kept running under names no fm command could find
        again. The next `fm create` of the same name adopted them, with every bind mount pointing
        into a directory that no longer existed, and failed on an nginx with no configuration.
        """
        if self.compose_file_manager.exists():
            self.output.change_head("Removing bench containers")
            self.docker_ops.remove_containers(remove_volumes=True, timeout=5)
            self.output.effect("Removed bench containers")

        if self.workers.compose_file_manager.exists():
            self.output.change_head("Removing bench workers containers")
            output = self.workers.docker_client.compose.down(remove_orphans=True, volumes=True, timeout=5, stream=True)
            self.output.live_lines(
                cast("Iterator[tuple[str, bytes]]", output), padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE
            )
            self.output.effect("Removed bench workers containers")

        if self.admin_tools.compose_file_manager.exists():
            self.output.change_head("Removing bench admin tools containers")
            # stream=False on purpose: down() with stream=True returns a LAZY iterator, and a
            # discarded iterator executes nothing -- this down silently never ran, and the bench's
            # mailpit-data volume outlived every delete (containers were only reaped because the
            # main compose down above removes them as orphans of the shared project).
            try:
                self.admin_tools.docker_client.compose.down(remove_orphans=True, volumes=True, timeout=5, stream=False)
                self.output.effect("Removed bench admin tools containers")
            except Exception as e:
                # Best-effort for CONTAINERS is safe (the sweep below re-checks them), but volumes
                # are not re-checked, so a failure here can orphan fm__<bench>__mailpit-data.
                # Say so instead of hiding it.
                self.logger.warning(f"{self.name}: admin-tools compose down failed: {e}")
                self.output.warning(
                    "Admin-tools cleanup failed; a mailpit-data volume may be left behind "
                    f"(check 'docker volume ls' for {get_container_name_prefix(self.name)}__mailpit-data)"
                )

        self._sweep_leftover_containers()
        # After the containers: a volume docker refuses to drop while something holds it is the
        # case this exists for, and the sweep above is what releases the holder.
        self._sweep_leftover_volumes()
        # Same ordering reason: a network with a container still attached refuses too, and by
        # here the container sweep has already cleared this bench's own.
        self._sweep_leftover_networks()

        self.output.change_head("Removing all bench files and directories")
        try:
            shutil.rmtree(self.path)
        except PermissionError:
            try:
                images = self.compose_file_manager.get_all_images()
                if "frappe" in images:
                    # `get_all_images` already carries the exact original reference under
                    # "image" -- reconstructing it from "name"/"tag" is both redundant and
                    # wrong for anything ImageRef.parse doesn't reduce to a plain tag (a digest
                    # pin has no "tag" to rejoin with, so that used to build "repo:None").
                    frappe_image = images["frappe"]["image"]
                    self.docker_client.run(
                        image=frappe_image,
                        entrypoint="/bin/sh",
                        command="-c 'chown -R frappe:frappe .'",
                        volume=[f"{self.path}/workspace:/workspace"],
                        stream=False,
                        rm=True,
                    )
                    shutil.rmtree(self.path)
            except Exception:
                raise BenchRemoveDirectoryError(self.name, self.path)

        self.output.effect("Removed all bench files and directories")

    def is_bench_created(self, retry=60, interval=1) -> bool:
        curl_command = "curl -I --max-time {retry} --connect-timeout {retry} {headers} {url}"
        url = "http://localhost"
        headers = ""
        if self.bench_config.environment_type == FMBenchEnvType.prod:
            headers = f"-H 'Host: {self.primary_domain}'"

        check_command = curl_command.format(retry=retry, headers=headers, url=url)

        for _ in range(retry):
            try:
                result = self.docker_client.compose.exec(
                    service="frappe",
                    command=check_command,
                    stream=False,
                    expected_failure=True,
                )
                for line in result.stdout:
                    if "HTTP/1.1 200 OK" in line:
                        return True
            except Exception:
                time.sleep(interval)
        return False

    def sync_workers_compose(
        self,
        force_recreate: bool = False,
        setup_supervisor: bool = True,
        include_default_workers: bool = True,
        include_custom_workers: bool = True,
        start: bool = True,
    ):
        extra = {
            "operation": "workers_sync_compose",
            "bench_name": self.name,
            "force_recreate": force_recreate,
            "setup_supervisor": setup_supervisor,
        }
        self.logger.debug(f"Syncing workers compose for bench: {self.name}", extra_fields=extra)
        try:
            self.worker_coordinator.sync_workers_compose(
                force_recreate=force_recreate,
                setup_supervisor=setup_supervisor,
                include_default_workers=include_default_workers,
                include_custom_workers=include_custom_workers,
                start=start,
            )
            self.logger.info(f"Workers compose synced for bench: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to sync workers compose for bench: {self.name}", extra_fields=extra)
            raise

    def backup_restore_workers_supervisor(self, backup_manager: BackupManager):
        self.worker_coordinator.backup_restore_workers_supervisor(backup_manager)

    def backup_workers_supervisor_conf(self):
        return self.worker_coordinator.backup_workers_supervisor_conf()

    def regenerate_workers_supervisor_conf(self):
        self.worker_coordinator.regenerate_workers_supervisor_conf()

    def get_bench_apps(self):
        return self.info_display.get_bench_apps()

    def get_db_connection_info(self, site: str | None = None):
        """One site's database credentials. None means the bench's own.

        `BenchDatabase.get_connection_info` always took a site; this did not forward one, so every
        caller got the primary's schema and password. The card printed them under a bare `db` label,
        which on a bench serving several sites read as bench-wide.
        """
        return self.database.get_connection_info(site)

    def has_certificate(self):
        return self.ssl.has_certificate()

    def remove_certificate(self):
        """
        Remove ALL SSL certificates for this bench.

        This removes certificates for the primary domain and all alias domains,
        including their symlinks, vhost configs, and acme.sh configurations.
        Then clears the certificate list in bench_config.

        Adopts `_legacy_ssl_certificates()` first: on an unmigrated or rolled-back bench
        `bench_config.ssl_certificates` is empty even though the raw file still names every
        domain, so without this `self.ssl.remove_all_certificates()` finds nothing and the
        certificate, its private key and its ACME registration survive the bench they belonged to.
        """
        extra = {"operation": "ssl_remove_certificate", "bench_name": self.name}
        self.logger.debug(f"Removing SSL certificate: {self.name}", extra_fields=extra)
        try:
            for certificate in self._legacy_ssl_certificates():
                self.ssl.certificate_manager.adopt_existing(certificate)
            self.ssl.remove_all_certificates()
            self.bench_config.ssl_certificates = []
            self.save_bench_config()
            self.logger.info(f"SSL certificate removed successfully: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to remove SSL certificate: {self.name}", extra_fields=extra)
            raise

    def update_certificate(self, certificate: SSLCertificate, raise_error: bool = True):
        extra = {"operation": "ssl_update_certificate", "bench_name": self.name, "raise_error": raise_error}
        self.logger.debug(f"Updating SSL certificate: {self.name}", extra_fields=extra)
        try:
            result = self.ssl.update_certificate(certificate, raise_error)
            if result:
                self.bench_config.set_primary_certificate(certificate)
            self.logger.info(f"SSL certificate updated: {self.name} (result: {result})", extra_fields=extra)
            return result
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to update SSL certificate: {self.name}", extra_fields=extra)
            raise

    def renew_certificate(self):
        extra = {"operation": "ssl_renew_certificate", "bench_name": self.name}
        self.logger.debug(f"Renewing SSL certificate: {self.name}", extra_fields=extra)
        try:
            result = self.ssl.renew_certificate()
            self.logger.info(f"SSL certificate renewed: {self.name} (result: {result})", extra_fields=extra)
            return result
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to renew SSL certificate: {self.name}", extra_fields=extra)
            raise

    def update_alias_domains(
        self,
        add_domains: list[str] | None = None,
        remove_domains: list[str] | None = None,
        site: str | None = None,
    ):
        """Add or remove alternate hostnames for ONE of this bench's sites.

        Works independently of SSL status: with SSL active the certificate set is regenerated, with
        SSL inactive only the config changes.

        Args:
            add_domains: hostnames to add as aliases of `site`
            remove_domains: hostnames to remove from `site`
            site: which site the aliases belong to. None means the bench's primary site, which is
                what `fm update BENCH` (no site part) asks for; `fm update BENCH/SITE` names one.
                An alias is an alternate FOR a site, so it cannot be attached to a bench.

        Raises:
            ValueError: attempting to remove a site's own name, which is not an alias
            Exception: certificate generation failed (the config is rolled back)
        """
        self.orchestrator.update_alias_domains(add_domains, remove_domains, site=site)

    def info(self, check_registry: bool = False):
        """
        Retrieves and displays information about the bench.

        This method retrieves various information about the site, such as site URL, site root, database details,
        Frappe username and password, root database user and password, and more. It then formats and displays
        this information using the richprint library.

        ``check_registry`` is ``fmx info --check-registry``: forwarded to ``display_info`` so a
        bare call never contacts the registry.
        """
        self.info_display.display_info(check_registry=check_registry)

    def _docker_ops_for_service(self, compose_service: str) -> BenchDockerOps:
        """Docker ops bound to the compose file that actually declares ``compose_service``.

        ``get_available_services`` advertises the union of the bench's three compose files,
        but ``self.docker_ops`` is bound to docker-compose.yml alone -- an admin-tools or
        worker service driven through it fails at the docker layer with `no such service`,
        even though it is running. Route it to the client that owns it instead.
        """
        for module, compose_name in (
            (self.admin_tools, "docker-compose.admin-tools.yml"),
            (self.workers, "docker-compose.workers.yml"),
        ):
            if not (self.path / compose_name).exists():
                continue
            if compose_service in module.compose_file_manager.get_services_list():
                return BenchDockerOps(
                    docker_client=module.docker_client,
                    compose_file_manager=module.compose_file_manager,
                    config=self.bench_config,
                    path=self.path,
                    output_handler=self.output,
                )
        return self.docker_ops

    def shell(
        self,
        compose_service: str,
        user: str | None,
        shell_path: str | None = None,
        use_run: bool = False,
        site: str | None = None,
        extra_run_args: list[str] | None = None,
    ):
        """
        Spawns a shell for the specified service and user.

        Args:
            service (str): The name of the service.
            user (str | None): The name of the user. If None, defaults to "frappe".
            shell_path (str | None): Path to shell executable (e.g., /bin/sh, /bin/bash).
            use_run (bool): Use 'docker compose run --rm' instead of 'docker compose exec'.
            site (str | None): Exported as FRAPPE_SITE so bare `bench` commands in the shell
                target this site instead of the bench-wide default.

        """
        return self._docker_ops_for_service(compose_service).shell(
            compose_service, user, shell_path=shell_path, use_run=use_run, site=site, extra_run_args=extra_run_args
        )

    def execute_command(
        self,
        compose_service: str,
        command: str,
        user: str | None = None,
        shell_path: str | None = None,
        use_run: bool = False,
        site: str | None = None,
        extra_run_args: list[str] | None = None,
    ) -> int:
        """
        Execute a single command in the specified service and return exit code.

        Args:
            compose_service: The name of the service
            command: The command to execute
            user: The name of the user (defaults to "frappe" for frappe service)
            shell_path: Path to shell executable (e.g., /bin/sh, /bin/bash)
            use_run: Use 'docker compose run --rm' instead of 'docker compose exec'
            site: Exported as FRAPPE_SITE so a bare `bench` command in `command` targets
                this site instead of the bench-wide default.

        Returns:
            Exit code of the executed command
        """
        return self._docker_ops_for_service(compose_service).execute_command(
            compose_service,
            command,
            user,
            shell_path=shell_path,
            use_run=use_run,
            site=site,
            extra_run_args=extra_run_args,
        )

    def get_log_file_paths(self):
        return self.info_display.get_log_file_paths()

    def handle_frappe_server_file_logs(self, follow: bool):
        """Print (and optionally follow) the bench's host-side log files.

        Through the data channel, not print(): these lines are fm's own result (it reads the
        files itself), so they belong on stdout verbatim AND in the log and the --events stream.
        Non-follow prints each file sequentially; follow then polls all files
        in one loop -- draining every available line per cycle and sleeping
        only when idle (plain files are always select()-readable, so polling
        is the portable tail strategy; the drain-then-sleep shape keeps it
        from busy-looping).
        """
        log_file_paths = self.get_log_file_paths()
        if not log_file_paths:
            self.output.print("[fm.warn]No log files found[/fm.warn]")
            return

        # Opened inside the try so a path that vanished between the existence check and
        # here closes the handles already opened instead of leaking them.
        files: list = []
        try:
            for path in log_file_paths:
                files.append(open(path))
            # Existing content first, file by file (no line-interleaving of
            # unrelated files, which zip_longest used to do).
            for handle in files:
                for line in handle:
                    self.output.data_raw(line.rstrip("\n"))

            if not follow:
                return

            while True:
                idle = True
                for handle in files:
                    while line := handle.readline():
                        self.output.data_raw(line.rstrip("\n"))
                        idle = False
                if idle:
                    time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            for handle in files:
                handle.close()

    def logs(self, follow: bool, service: str | None = None):
        """
        Display logs for the site or a specific service.

        Args:
            follow (bool): Whether to continuously follow the logs or not.
            service (str, optional): The name of the service to display logs for. If not provided, logs for the entire site will be displayed.
        """
        self.output.change_head("Showing logs")
        try:
            if not service:
                self.handle_frappe_server_file_logs(follow=follow)
            else:
                ops = self._docker_ops_for_service(service)
                if not ops._is_service_running(service):  # noqa: SLF001
                    # Raise, do not print-and-return: `fm logs BENCH --service nginx` printed this
                    # error and still exited 0, so a script could not tell empty logs from a
                    # container that was never up. `fm shell` already exits 1 for this exact
                    # condition, so the two disagreed.
                    raise BenchServiceNotRunning(self.name, service)
                ops.logs(services=[service], follow=follow)

        except KeyboardInterrupt:
            pass

    def attach_to_bench(
        self,
        user: str,
        extensions: list[str],
        workdir: str,
        debugger: bool = False,
        editor: "CodeEditor | None" = None,
    ) -> None:
        """
        Prepares the bench's container for VS Code and Zed, then launches the chosen editor.

        Args:
            user: Username to be used in the container
            extensions: List of VS Code extensions to install
            workdir: Working directory path inside container
            debugger: Whether to setup debugging configuration
            editor: Which editor to launch; None keeps VS Code when its CLI is present

        Raises:
            BenchNotRunning: If the bench container is not running
            BenchAttachTocontainerFailed: If attaching to container fails
        """
        return self.devtools.attach_to_bench(user, extensions, workdir, debugger, editor)

    @property
    def sites_dir(self) -> Path:
        """Frappe's `sites/` directory, which holds one directory per site plus its shared files."""
        return host_bench_dir(self.path) / "sites"

    def site_schemas(self) -> list[SiteSchema]:
        """The sites fm MANAGES, from `[sites]`, each with the schema read off its own site config.

        The config is the only source of truth for which sites exist. The filesystem is a
        reconciliation input: reported by :meth:`unmanaged_site_dirs`, never acted on.

        Enumerating the filesystem instead looks attractive for delete, whose job is cleaning up
        what exists, and it is a data-loss path. Someone runs `bench new-site test.localhost` by hand
        inside `fm shell`; fm never provisioned that schema and has no record of it; under
        filesystem enumeration `fm delete BENCH --all-sites` would find the directory, read its
        `db_name` and DROP it. Config-as-truth cannot do that, because fm only ever destroys what it
        wrote down.

        The schema itself still comes from disk, because `sites/<site>/site_config.json` is the only
        place a site's `db_name` is recorded.

        An EMPTY (or missing) `[sites]` table is not "no sites": it is also what a bench predating
        v1.0.0 looks like, or one whose migration got rolled back (rollback restores the
        pre-migration config). `fmx migrate`'s own `_write_sites_table` step treats every site
        directory on disk as THIS bench's record for exactly that config shape, and would write
        each one into `[sites]` the next time it ran -- so falling back to the same
        `read_sites_on_disk` here answers the question migrating first would, without requiring
        that migration to have happened. Without this, `fmx delete` -- deliberately exempt from the
        migration gate -- saw zero sites, dropped nothing even with `--delete-fm-managed-db`, and
        then deleted the directory holding the only record of every schema in it. A bench whose
        `[sites]` already has entries never falls back: a site on disk that table does not name is
        `unmanaged_site_dirs()`'s case, not this one.
        """
        recorded = self.bench_config.sites
        names = sorted(recorded) if recorded else sorted(read_sites_on_disk(self.path))

        schemas: list[SiteSchema] = []
        for site in names:
            schema: str | None = None
            config = self.sites_dir / site / "site_config.json"
            # ABSENT is not the same as unreadable. A file that exists and will not parse may hold
            # the only record of a live schema, and blocks removal. A file that is not there holds
            # no record, so the entry can be cleared: see `SiteSchema.absent`.
            absent = not config.is_file()
            with contextlib.suppress(OSError, ValueError):
                schema = json.loads(config.read_text()).get("db_name") or None

            external = self.bench_config.get_database_config(site)
            schemas.append(
                SiteSchema(
                    site=site,
                    schema=schema,
                    external_host=external.host if external else None,
                    engine=self.bench_config.get_database(site).type,
                    absent=absent,
                ),
            )

        return schemas

    def unmanaged_site_dirs(self) -> list[str]:
        """Site directories on disk that `[sites]` does not record, sorted.

        Reported, never acted on: fm will not drop a schema it did not provision. A directory counts
        as a site when it holds `site_config.json`, which is what Frappe writes and what carries
        `db_name`, and which also excludes `sites/assets` without needing a list of names to skip.

        An empty `[sites]` means `site_schemas()` has already claimed every site on disk (see its
        docstring), so nothing here is unmanaged by construction -- the same `read_sites_on_disk`
        fallback is `recorded` in that case too. Only a NON-empty `[sites]` can leave a directory
        genuinely unmanaged: one `bench new-site` added after this bench was already migrated.
        """
        if not self.sites_dir.is_dir():
            return []

        recorded = set(self.bench_config.sites) if self.bench_config.sites else read_sites_on_disk(self.path)
        return sorted(
            entry.name
            for entry in self.sites_dir.iterdir()
            if entry.is_dir() and entry.name not in recorded and (entry / "site_config.json").is_file()
        )

    def _legacy_ssl_certificates(self) -> list[SSLCertificate]:
        """Certificates `remove_certificate` must still find when `[ssl].certificates` is empty.

        0.19 wrote this array at the TOP LEVEL of `bench_config.toml`; `fmx migrate`'s
        `_rewrite_ssl_table` relocates it into `[ssl]`, and `BenchConfig` deliberately reads only
        the new location (same rule as `[sites]`, and for the same reason: teaching the shared
        loader a second shape is the change that caused three separate bugs in this cycle). `fmx
        delete` is exempt from the migration gate, so an unmigrated or rolled-back bench reaches
        here with `bench_config.ssl_certificates` empty while the raw file still names every
        domain, its ACME registration and its private key. Read straight off the raw document,
        the same way `site_schemas` reads disk instead of trusting `[sites]` alone.

        Empty whenever the migrated shape already has entries: a stale top-level copy never
        outlives its own migration (`_rewrite_ssl_table` either moves it or drops it as orphaned),
        so there is nothing here a migrated bench's `[ssl].certificates` could disagree with.
        """
        if self.bench_config.ssl_certificates:
            return []
        root = getattr(self, "path", None)
        if root is None:
            return []
        config_path = root / CLI_BENCH_CONFIG_FILE_NAME
        if not config_path.is_file():
            return []
        with contextlib.suppress(OSError, ValueError):
            raw = tomlkit.parse(config_path.read_text()).get("ssl_certificates")
            if isinstance(raw, list):
                certificates: list[SSLCertificate] = []
                for entry in raw:
                    if not isinstance(entry, MutableMapping):
                        continue
                    with contextlib.suppress(Exception):
                        certificates.append(CERTIFICATE_ADAPTER.validate_python({"domain": self.name, **dict(entry)}))
                return certificates
        return []

    def _legacy_alias_domains(self) -> list[str]:
        """This bench's alternate hostnames when `[sites]` cannot say so.

        0.19 kept `alias_domains` as a flat bench-level list; `fmx migrate` moves it under the
        primary site's `[sites."<site>".alias_domains]`, and `BenchConfig` deliberately reads only
        the new location (same rule, same reason, as `_legacy_ssl_certificates` above). `remove_bench`
        uses `self.domains` to find every upload-limit/HSTS proxy fragment to drop, and that
        property answers from `[sites]` alone -- empty of aliases on an unmigrated or rolled-back
        bench -- so without this an alias's fragment outlives the bench and silently applies to
        whatever domain is pointed at its old hostname next.
        """
        if self.bench_config.sites:
            return []
        root = getattr(self, "path", None)
        if root is None:
            return []
        config_path = root / CLI_BENCH_CONFIG_FILE_NAME
        if not config_path.is_file():
            return []
        with contextlib.suppress(OSError, ValueError):
            raw = tomlkit.parse(config_path.read_text()).get("alias_domains")
            if isinstance(raw, list):
                return [str(domain) for domain in raw]
        return []

    def remove_database_and_user(self, site: str | None = None):
        """Drop one site's schema and user from mariadb. None means this bench's own site."""
        extra = {"operation": "db_remove", "bench_name": self.name, "site": site}
        self.logger.debug(f"Removing database and user for bench: {self.name}", extra_fields=extra)
        try:
            self.database.remove_database_and_user(site)
            self.logger.info(f"Database and user removed for bench: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to remove database and user for bench: {self.name}", extra_fields=extra)
            raise

    def _confirm_removal(self) -> bool:
        """Ask whether to remove this bench. `--yes` skips the caller, not this.

        The default is always 'no': the choice InquirerPy renders for a bare Enter has to be the
        non-destructive one. There used to be a `default_choice` bool here that let a caller ask
        for NO default at all -- `prompt_ask(default=None)` -- and InquirerPy has no concept of
        "no highlight" for that: it highlights whichever choice is listed first, which is 'yes'.
        Nobody actually wanted that; every real caller wanted 'no' as the default, so the switch
        that could turn it off is gone rather than fixed in place.
        """
        return (
            self.output.prompt_ask(
                prompt=f"🤔 Do you want to remove [bold][fm.ok]'{self.name}'[/bold][/fm.ok]",
                choices=["yes", "no"],
                default="no",
                required_flag="--yes or -y",
            )
            == "yes"
        )

    def republish_site_map(self) -> None:
        """Re-render compose from the recorded sites and RECREATE nginx + schedule so they both
        pick the map up.

        `export_to_compose_inputs` builds `VIRTUAL_HOST` and `SITE_MAPPINGS` from `[sites]`, so this
        is the step that makes an added site reachable and a removed one unreachable. The SAME
        regen also rewrites `extra_hosts` on `frappe`, `socketio` AND `schedule` (every domain the
        bench now serves, pointed at the global proxy -- see `generate_compose`), so a site added
        after the first one changes schedule's own compose entry too, not just nginx's.

        Recreated, not restarted or reloaded. Both of those keep the container, and a container keeps
        the environment it was created with: a restart re-ran the old `SITE_MAPPINGS` and the added
        site got a 503 from its own bench's nginx while `fm` reported it published. `VIRTUAL_HOST` is
        read off this container by the global proxy too, so the same recreation is what makes the new
        hostname routable from outside at all.

        The entrypoint re-renders `conf.d/default.conf` on every boot, so recreating is also what
        makes nginx read the new map: the generated file is output, never state.

        `schedule` is named explicitly, alongside `nginx`: it carries the same `extra_hosts` change
        as `frappe`/`socketio` but has no `depends_on` link to nginx, so `--force-recreate`'s cascade
        never reaches it on its own -- left out, a site added to a running bench would leave schedule's
        background jobs resolving every OTHER site's domain but the new one, undetected until the
        next bench-mutating command's leftover check named it for an operator to apply by hand.

        Callers save the config first: this reads it, it does not write it.
        """
        compose_inputs = self.bench_config.export_to_compose_inputs()
        compose_inputs.setdefault("environment", {})
        compose_inputs["environment"]["frappe"] = compose_inputs["environment"].get("frappe", {})
        compose_inputs["environment"]["frappe"]["FRAPPE_ENV"] = self.bench_config.environment_type.value
        self.generate_compose(compose_inputs)

        self.output.change_head("Publishing the site map to nginx")
        output = self.docker_client.compose.up(
            services=["nginx", "schedule"], detach=True, pull="never", force_recreate=True, stream=True
        )
        self.output.live_lines(
            cast("Iterator[tuple[str, bytes]]", output), padding=(0, 0, 0, 2), line_filters=DOCKER_LINE_NOISE
        )

        # `nginx` depends_on frappe + socketio, so `--force-recreate` above recreated all three,
        # not just nginx -- the same reach `fm restart` has, verified the same way it does: ask
        # gunicorn directly, then ask through the just-recreated nginx, which is the one that can
        # see an upstream still pointed at an address nothing answers on anymore. `schedule` is
        # named on the same `up` call rather than left to a cascade it is not part of.
        self.orchestrator.verify_bench_server_responding()
        self.orchestrator.verify_site_reachable_through_nginx()

        self.output.effect(f"Published the site map to nginx for {self.name}")

    def remove_site(
        self, site: str, delete_fm_managed_db: bool | None = None, delete_backups: bool = False
    ) -> bool:
        """Remove ONE site. The bench, its containers and its other sites keep running.

        The order is the reverse question to the one `fm create BENCH/SITE` answers. There, routing
        goes last so traffic never reaches a site that does not work yet. Here the map is rewritten
        last too, but for a different reason: the config is the record of what exists, so it must not
        claim the site is gone while its files are still on disk. An abort part-way leaves the site
        recorded, present and routed, which is a state a retry fixes. Removing it from the config
        first would leave config and disk disagreeing, which no retry reaches.
        """
        extra = {"operation": "site_remove", "bench_name": self.name, "site": site}
        self.logger.debug(f"Removing site {site} from bench {self.name}", extra_fields=extra)

        recorded = {entry.site: entry for entry in self.site_schemas()}
        entry = recorded.get(site)
        if entry is None:
            raise BenchException(
                self.name,
                message=f"{self.name} has no site '{site}' on disk. It serves {', '.join(sorted(recorded)) or 'no sites'}.",
            )

        why = self._resolve_site_schema(entry, delete_fm_managed_db)
        if why is not None:
            raise orphaned_database_error(self, [(entry, why)])

        # Its own domains only: the site map is what says which of the bench's hostnames are this
        # site's, and the other sites' certificates must survive.
        site_domains = {domain for domain, mapped in self.bench_config.get_site_mappings().items() if mapped == site}
        for domain in sorted(site_domains):
            try:
                self.ssl.remove_certificate(domain)
            except Exception as e:
                self.output.warning(f"Could not remove the certificate for {domain}: {e}")

        site_dir = self.sites_dir / site
        if site_dir.exists():
            shutil.rmtree(site_dir)
            # The irreversible step of the command whose whole job is deleting, and it ran with
            # no message at any level. Always printed: you should not need a flag to learn that
            # your site's files are gone.
            self.output.effect(f"Deleted {site}'s files at {site_dir}")

        # Everything below is cleanup AFTER the dangerous part, so each piece warns and continues:
        # the schema and the directory are gone by now, and refusing to finish would leave the site
        # half-removed and still recorded. `site_domains` was captured above, before the `[sites]`
        # entry is popped, because the map is the only thing that says which hostnames were this
        # site's.
        self._remove_proxy_upload_limits(site_domains)
        self._remove_proxy_hsts(site_domains)
        self._remove_site_nginx_conf_dir(site)
        self._forget_site_backups(site, delete_backups=delete_backups)
        try:
            remove_site_tls(self.path, site)
        except Exception as e:
            self.output.warning(f"Could not remove the database TLS material for {site}: {e}")

        self.bench_config.sites.pop(site, None)
        # The one way out of an unfinished create (see SiteCreationRecord): removing the site it
        # names closes the record too, so a rerun of `fmx create BENCH/SITE` is not refused for a
        # site that no longer exists.
        if self.bench_config.site_creation and self.bench_config.site_creation.site == site:
            self.bench_config.site_creation = None
        # Its own domains, so a certificate covering another site's hostname survives. The bench's
        # aliases map to the primary site, so removing the primary takes its aliases with it.
        self.bench_config.ssl_certificates = [
            cert for cert in (self.bench_config.ssl_certificates or []) if cert.domain not in site_domains
        ]
        self.save_bench_config(print_message=False)

        self.republish_site_map()
        self.logger.info(f"Site removed: {site} from {self.name}", extra_fields=extra)
        return True

    def _remove_site_nginx_conf_dir(self, site: str) -> None:
        """Drop the removed site's own `custom/<site>/` directory in the bench nginx conf.

        Ownership here is the PATH, not a marker: fm creates this directory, names it after a site
        it records, and generates every file in it, so once the site is gone the whole directory
        names nothing. The marker rule applies to the proxy's shared `vhost.d/<domain>`, where fm
        cannot tell its own content from another writer's; carrying it here meant the sweep had to
        be taught about each filename separately, and it knew about `auth.conf` and
        `upload-limit.conf` while `admin-tools.conf` outlived every deleted site.

        A resurrected site of the same name is the case that bites: it would inherit the old
        site's admin-tools routing and auth without anything saying so.
        """
        conf_dir = self.path / "configs" / "nginx" / "conf" / "custom" / site
        if not conf_dir.is_dir():
            return
        try:
            shutil.rmtree(conf_dir)
        except OSError as e:
            self.output.warning(f"Could not remove the nginx conf directory for {site}: {e}")

    def _remove_proxy_upload_limits(self, domains: set[str]) -> None:
        """Drop the removed site's upload-limit drop-in fragments.

        `apply_upload_limit` writes one fragment per served domain, and nothing used to take them
        away: they outlived the site, so a domain later pointed at another bench inherited a stale
        `client_max_body_size` from a site that no longer exists.
        """
        dropins = ProxyDropins.for_services_path(self.services.path)
        if not dropins.vhostd_dir.exists():
            return
        for domain in sorted(domains):
            try:
                dropins.remove(domain, "upload-limit")
            except Exception as e:
                self.output.warning(f"Could not clear the proxy upload limit for {domain}: {e}")

    def _remove_proxy_hsts(self, domains: set[str]) -> None:
        """Drop the removed site's HSTS drop-in fragments (see `apply_hsts`).

        Same shape as `_remove_proxy_upload_limits`, for the same reason: `apply_hsts` writes one
        fragment per served domain, and without this it outlived the site, so a domain later
        pointed at another bench inherited a stale header override -- an `off` from a site that no
        longer exists silently muting a header the NEW site's config asks for, or the reverse.
        """
        dropins = ProxyDropins.for_services_path(self.services.path)
        if not dropins.vhostd_dir.exists():
            return
        for domain in sorted(domains):
            try:
                dropins.remove(domain, "hsts")
            except Exception as e:
                self.output.warning(f"Could not clear the proxy HSTS override for {domain}: {e}")

    def _forget_site_backups(self, site: str, *, delete_backups: bool) -> None:
        """Drop the removed site's rows from every deploy-history `backups` map.

        Rollback iterates that map per site, so a row naming a site the bench no longer serves aims
        a restore at a schema that is gone, and `fm prune` keeps its dump alive forever.

        The dump FILES are kept unless asked for, because a backup is the last copy of something and
        deleting one is not undoable. Kept files are named on the way out: dropping the rows means
        `fm prune` can no longer see them, so an unnamed leftover would be permanent invisible
        garbage. When asked, a dump is deleted only if no REMAINING row references it, which is the
        same rule prune uses, so a dump shared with another release survives.
        """
        state = self.bench_config.deployments
        if state is None:
            return
        # `current`/`previous` are full records now too (not just history rows), so both have to be
        # walked alongside history or a site removed right after its deploy (before any pruning ever
        # touches that row) would leave its dump orphaned in `current`/`previous` alone.
        records = [r for r in (state.current, state.previous, *state.history) if r is not None]
        if not records:
            return

        orphaned = [row.backups.pop(site) for row in records if site in row.backups]
        if not orphaned:
            return

        still_referenced = {path for row in records for path in row.backups.values()}
        unreferenced = [path for path in dict.fromkeys(orphaned) if path not in still_referenced]
        if not unreferenced:
            return

        if not delete_backups:
            self.output.warning(
                f"Kept {len(unreferenced)} database dump(s) for the removed site; nothing references "
                f"them now, so delete them by hand or pass --delete-backups next time: "
                f"{', '.join(unreferenced)}"
            )
            return

        deleted = 0
        for path in unreferenced:
            try:
                Path(path).unlink(missing_ok=True)
                deleted += 1
            except Exception as e:
                self.output.warning(f"Could not delete the database dump {path}: {e}")
        if deleted:
            # The operator ASKED for these to go, and only the failures spoke. The keep branch
            # above already names its files; this one said nothing at all.
            self.output.effect(f"Deleted {deleted} database dump(s) for the removed site")

    def _require_every_schema_resolved(self, outstanding: "list[tuple[SiteSchema, str]]") -> None:
        """The gate. Nothing may destroy the bench directory while a schema is unaccounted for."""
        if outstanding:
            raise orphaned_database_error(self, outstanding)

    def remove_bench(
        self,
        delete_fm_managed_db: bool | None = None,
        prompt: bool = True,
    ) -> bool:
        """Remove the bench: its certificate, then its schema, then its containers and directory.

        This is the ONE implementation of that sequence. `BenchService.delete_bench` carried a second
        copy for the `--yes` path that differed only in skipping the confirmation below, and the two
        had already drifted: the database question named the bench here and the site there. Under
        multi-site each copy would have grown a per-site loop and partial-failure gating, so they are
        collapsed before that happens.

        Args:
            delete_fm_managed_db: None prompts when the schema is fm's to drop
            prompt: False skips the confirmation entirely, which is what `--yes` means
        """
        extra = {"operation": "bench_remove", "bench_name": self.name}
        self.logger.debug(f"Attempting to remove bench: {self.name}", extra_fields=extra)

        if prompt and not self._confirm_removal():
            self.logger.debug(f"Bench removal cancelled by user: {self.name}", extra_fields=extra)
            return False

        from frappe_manager.output_manager import spinner

        try:
            with spinner(self.output, "Removing bench"):
                try:
                    self.remove_certificate()
                except Exception as e:
                    self.output.warning(str(e))

                # `remove_certificate` only strips the https-redirect fragment it owns
                # (`ProxyDropins`, concern `https-redirect`); the upload-limit directive and HSTS
                # override each site picked up over its life (`apply_upload_limit`, `apply_hsts`)
                # are separate fragments for the same domain and neither is cleared by it.
                # `remove_site` already does this for one site leaving the bench; a bench going
                # away entirely needs it for every domain it ever served, or a domain later
                # repointed at another bench silently inherits this one's stale cap and header
                # override. `_legacy_alias_domains` covers the aliases `self.domains` cannot see
                # on an unmigrated or rolled-back bench (see its docstring).
                domains = set(self.domains) | set(self._legacy_alias_domains())
                self._remove_proxy_upload_limits(domains)
                self._remove_proxy_hsts(domains)

                # The gate. With one site there were two outcomes: the schema was dealt with, or
                # nothing was removed. With N there is a partial: sites 1 and 2 drop, site 3 fails,
                # and site 3's schema name exists ONLY inside the directory about to be deleted. So
                # the directory goes only once EVERY site is resolved, where resolved means dropped,
                # deliberately left because it is external, or declined by the operator.
                try:
                    outstanding = self._handle_database_deletion(delete_fm_managed_db)
                except Exception as e:
                    raise orphaned_database_error(self, [(entry, str(e)) for entry in self.site_schemas()]) from e

                self._require_every_schema_resolved(outstanding)

                self.remove_containers_and_dirs()

            self.logger.info(f"Bench removed successfully: {self.name}", extra_fields=extra)
            return True
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to remove bench: {self.name}", extra_fields=extra)
            raise

    def external_database_config(self, site: str | None = None) -> DatabaseConfig | None:
        """The `[database]` entry for one site, or None when its schema is on fm's `mariadb`.

        Presence is the switch: an entry means the schema lives on a server fm does not own. Keyed
        by SITE, because one bench can hold one site on `mariadb` and another on an external
        server, and that mixture is normal rather than exceptional.
        """
        return self.bench_config.get_database_config(site or self.site_name)

    def _resolve_site_schema(self, entry: SiteSchema, delete_fm_managed_db: bool | None) -> str | None:
        """Deal with ONE site's schema. None when resolved, else why it is still outstanding.

        Resolved means dropped, deliberately left because it is external, or declined. Declining is
        a resolution: the operator chose to keep the schema, so nothing is orphaned by surprise.
        """
        if entry.absent:
            # Nothing on disk to account for, so nothing to block on: the record is all that is
            # left of this site and clearing it is the only remedy for a `[sites]` entry `fm info`
            # reports as missing. Said out loud rather than done quietly, because fm mints a
            # schema as `fm_<site>_<hex>` and writes the name ONLY into the site config that is
            # gone, so if a schema was ever created for this site its name is no longer knowable.
            self.output.warning(
                f"{entry.site}: no site_config.json, so there is no schema name to drop. Clearing "
                f"the record. If a schema was created for it, it is still on {entry.engine.value} under a name "
                f"beginning 'fm_' that only a listing can now reveal.",
            )
            return None

        if entry.unreadable:
            # Not resolvable: fm cannot say whether a schema is out there, so it must not destroy
            # the directory that would answer the question.
            return "schema name could not be read from its site config"

        if entry.external_host is not None:
            # fm could drop this: the site's own grant carries DROP and its password is in
            # site_config.json. It does not, because the schema is not fm's to drop. Never dropped
            # and never asked about, only reported, so manual cleanup is possible.
            self.output.effect(
                f"[fm.info]{entry.site}[/fm.info]: schema '[bold]{entry.schema}[/bold]' on "
                f"'[bold]{entry.external_host}[/bold]' left in place (fmx does not own it)",
                changed=False,
            )
            return None

        should_delete = delete_fm_managed_db

        if should_delete is None:
            should_delete = (
                self.output.prompt_ask(
                    prompt=f"🗄️  Do you want to remove the database for site '[bold]{entry.site}[/bold]' from {entry.engine.value}?",
                    choices=["yes", "no"],
                    default="no",
                    required_flag="--delete-fm-managed-db or --no-delete-fm-managed-db",
                )
                == "yes"
            )

        if should_delete:
            self.remove_database_and_user(entry.site)
        else:
            self.output.effect(
                f"[fm.info]{entry.site}[/fm.info]: skipped database deletion from {entry.engine.value}",
                changed=False,
            )

        return None

    def _handle_database_deletion(self, delete_fm_managed_db: bool | None) -> list[tuple[SiteSchema, str]]:
        """Account for every site's schema, and report the ones left outstanding.

        Returns the sites the caller must NOT destroy the directory for. An empty list means every
        schema was dropped or deliberately left, which is the only state where the bench directory
        can go. A drop that raises is caught here rather than aborting the loop, so one broken site
        does not leave the other schemas unaccounted for as well.

        Args:
            delete_fm_managed_db: None asks per site, True drops, False keeps
        """
        extra = {"operation": "db_handle_deletion", "bench_name": self.name}
        self.logger.debug(f"Handling database deletion for bench: {self.name}", extra_fields=extra)

        # Reported, never acted on. These directories are about to be deleted with the bench, and
        # their schemas are NOT fm's to drop, so the operator has to be told where to find them
        # -- by name, not just by file -- while the files that name them still exist.
        for unmanaged in self.unmanaged_site_dirs():
            config = self.sites_dir / unmanaged / "site_config.json"
            schema = user = None
            with contextlib.suppress(OSError, ValueError):
                site_config = json.loads(config.read_text())
                schema = site_config.get("db_name") or None
                # v16 has a real `db_user` key, so the login user no longer has to equal the
                # schema name; v15 has no such key and falls back to it, as before.
                user = site_config.get("db_user") or schema
            if schema:
                engine = self.bench_config.get_database(unmanaged).type
                self.output.warning(
                    "\n".join(
                        [
                            f"sites/{unmanaged}/ exists on disk but is not in bench_config.toml, so fmx will "
                            f"not touch it: schema '{schema}' (user '{user}') on {engine.value}. Its only "
                            f"recorded name is {config}, which this command is about to delete. Drop it by "
                            "hand first if you want it gone:",
                            *_drop_statements(schema, engine, user),
                        ]
                    )
                )
            else:
                self.output.warning(
                    f"sites/{unmanaged}/ exists on disk but is not in bench_config.toml. fmx will not "
                    f"touch its schema. Its name was in {config}, about to be deleted along with it."
                )

        outstanding: list[tuple[SiteSchema, str]] = []
        for entry in self.site_schemas():
            try:
                why = self._resolve_site_schema(entry, delete_fm_managed_db)
            except Exception as e:
                self.logger.exception(f"Database deletion failed for site {entry.site}", extra_fields=extra)
                why = str(e)

            if why is not None:
                outstanding.append((entry, why))

        self.logger.info(
            f"Database deletion handled: {self.name} ({len(outstanding)} outstanding)", extra_fields=extra
        )
        return outstanding

    def ensure_workers_running_if_available(self):
        extra = {"operation": "workers_ensure_running", "bench_name": self.name}
        self.logger.debug(f"Ensuring workers running if available for bench: {self.name}", extra_fields=extra)
        try:
            self.worker_coordinator.ensure_workers_running_if_available()
            self.logger.info(f"Workers status ensured for bench: {self.name}", extra_fields=extra)
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to ensure workers for bench: {self.name}", extra_fields=extra)
            raise

    def ensure_admin_tools_running_if_available(self):
        if self.admin_tools.compose_file_manager.exists():
            if self.bench_config.admin_tools:
                admin_tools_running = False
                try:
                    services = self.admin_tools.compose_file_manager.get_services_list()
                    containers = self.admin_tools.compose_file_manager.get_container_names().values()
                    all_statuses = self.admin_tools.docker_client.compose.get_all_services_status()
                    running_statuses = {
                        status["Service"]: status["State"]
                        for status in all_statuses
                        if status.get("Name") in containers
                    }
                    admin_tools_running = all(running_statuses.get(service) == "running" for service in services)
                except Exception:
                    admin_tools_running = False

                if not admin_tools_running:
                    if self.running:
                        self.admin_tools.enable()
            else:
                atleast_one_service_running = False

                try:
                    services = self.admin_tools.compose_file_manager.get_services_list()
                    containers = self.admin_tools.compose_file_manager.get_container_names().values()
                    all_statuses = self.admin_tools.docker_client.compose.get_all_services_status()
                    running_services = {
                        status["Service"]: status["State"]
                        for status in all_statuses
                        if status.get("Name") in containers
                    }
                    # .values(), not the mapping itself: iterating it compared SERVICE NAMES to
                    # "running", which is never true, so admin tools were never disabled while
                    # the bench config recorded them off and the containers kept answering.
                    for state in running_services.values():
                        if state == "running":
                            atleast_one_service_running = True
                except Exception:
                    atleast_one_service_running = False

                if atleast_one_service_running:
                    self.admin_tools.disable()

    def sync_admin_tools_compose(self):
        extra = {"operation": "admin_tools_sync_compose", "bench_name": self.name}
        self.logger.debug(f"Syncing admin tools compose for bench: {self.name}", extra_fields=extra)
        try:
            self.admin_tools.generate_compose()
            restart_required = self.admin_tools.enable(force_recreate_container=True)
            self.logger.info(f"Admin tools compose synced for bench: {self.name}", extra_fields=extra)
            return restart_required
        except Exception as e:
            extra["error"] = str(e)
            self.logger.exception(f"Failed to sync admin tools compose for bench: {self.name}", extra_fields=extra)
            raise

    def get_apps_dev_requirements(self) -> list[str]:
        """Parse pip requirement string to package name and version"""
        return self.devtools.get_apps_dev_requirements()

    def remove_dev_packages(self):
        return self.devtools.remove_dev_packages()

    def install_dev_packages(self):
        return self.devtools.install_dev_packages()

    def is_supervisord_running(self, interval: int = 2, timeout: int = 30):
        return self.supervisor.is_supervisord_running(interval, timeout)

    def reset(self, admin_password: str | None = None, site: str | None = None):
        """Reinstall one site: drop its schema and recreate it empty. None means the bench's own."""
        from frappe_manager.site_manager.modules.auth import generate_password

        target = site or self.site_name
        admin_pass = None

        if admin_password:
            admin_pass = admin_password
        else:
            if not admin_pass:
                site_config = self.get_bench_site_config(target)
                if "admin_password" in site_config:
                    admin_pass = site_config["admin_password"]
                    self.output.debug("Used admin_password defined in site_config.json")

            if not admin_pass:
                common_site_config = self.get_common_bench_config()
                if "admin_password" in common_site_config:
                    admin_pass = common_site_config["admin_password"]
                    self.output.debug("Used admin_password defined in common_site_config.json")

        if not admin_pass:
            # Nothing recorded anywhere, and a reinstall replaces the password regardless: minting
            # one is the same answer the prompt was asking the operator to invent, without stopping
            # a recovery path to ask. `--admin-pass` still wins.
            admin_pass = generate_password()
            blocks.fact(self.output, f"No admin password recorded; minted one for {target}", admin_pass)

        self.output.change_head(f"Resetting bench site {target}")

        # Recorded BEFORE the reinstall, not after. `bench reinstall` builds the site while
        # site_config.json still holds the old value, so writing afterwards left the file claiming
        # a password that was never set: every reset installed the PREVIOUS reset's password, and
        # `--admin-pass` appeared to do nothing while the file agreed it had worked.
        #
        # `target`, not the bench's own site. Resetting a named site used to read the PRIMARY
        # site's recorded password as the fallback and then record the new one against the primary
        # too, so `fm reset shop/b.example.com` reset b with shop.localhost's password and
        # overwrote shop.localhost's record with it. Two wrong sites in one command, both silent.
        self.set_bench_site_config(target, {"admin_password": admin_pass})

        self.site_manager.reset_bench_site(admin_pass, site=target)

        self.output.effect(f"Reset bench site {target}")

    def restart_supervisor_service(
        self,
        service: str,
        docker_client_obj: DockerClient | None = None,
        timeout: int = 30,
        interval: int = 1,
        force: bool = False,
    ):
        return self.supervisor.restart_supervisor_service(service, docker_client_obj, timeout, interval, force)

    def restart_web_containers_services(
        self, use_container_restart: bool = False, force: bool = False, recreate: bool = False
    ):
        """
        Restarts frappe server and socketio containers.

        Args:
            use_container_restart: If True, restart the existing containers in place (`docker restart`).
                If False, restart supervisor processes.
            force: If True, use aggressive restart (timeout=0 for container, stop+start for supervisor).
            recreate: If True, REPLACE the containers (`compose up --force-recreate`) rather than
                restarting them -- the only way a new image pulled under the same tag, or a compose/env
                change, actually takes effect; `use_container_restart` reuses the same container and
                cannot apply either. Takes priority over `use_container_restart`.
        """
        web_services = [
            SiteServicesEnum.frappe.value,
            SiteServicesEnum.socketio.value,
        ]

        if recreate or use_container_restart:
            if recreate:
                self.docker_client.compose.up(services=web_services, detach=True, pull="never", force_recreate=True)
            else:
                self.docker_ops.restart_services(web_services, force=force)
            # nginx resolves `frappe` and `socketio` ONCE, at config parse, and caches the addresses
            # for the life of the process (the same property the compose template notes at its
            # `depends_on`). A container restart gives both new addresses, so nginx keeps proxying to
            # ones nothing answers on and every request 504s until something restarts it -- the app
            # answers 200 from inside its own container while the site is dead from outside. The
            # supervisor path below never moves a container, so it does not need this.
            self.restart_nginx_service(force=force)
        else:
            for service in web_services:
                self.output.change_head(f"Restarting web services - {service}")
                is_restarted = self.restart_supervisor_service(service, force=force)
                if is_restarted:
                    action = "Stopped and started" if force else "Restarted"
                    self.output.effect(f"{action} supervisor processes - {service}")

    def restart_redis_services_containers(self):
        """Restart the redis containers fm actually owns.

        Decided per SIDE, because `[redis]` is per side: a bench with an external queue and a
        local cache still has a `redis-cache` container to restart. Skipping both on any
        `[redis]` table -- the old behaviour -- left the one container fm does own un-restarted.
        """
        external = self.bench_config.redis
        redis_services = [
            service
            for service, moved_out in (
                (SiteServicesEnum.redis_cache.value, bool(external and external.cache)),
                (SiteServicesEnum.redis_queue.value, bool(external and external.queue)),
            )
            if not moved_out
        ]
        if not redis_services:
            self.output.debug("Skipped redis service restart: bench uses an external redis for both sides")
            return

        self.output.change_head(f"Restarting redis services - {' '.join(redis_services)}")
        self.docker_ops.restart_services(redis_services)
        self.output.effect(f"Restarted redis services - {' '.join(redis_services)}")

    def restart_nginx_service(self, force: bool = False):
        """
        Restarts nginx container.

        Args:
            force: If True, use timeout=0 for immediate kill. If False, use default graceful timeout.
        """
        nginx_service = [SiteServicesEnum.nginx.value]
        self.output.change_head("Restarting nginx service")
        self.docker_ops.restart_services(nginx_service, force=force)
        action = "Force restarted" if force else "Restarted"
        self.output.effect(f"{action} nginx service")

    def restart_workers_containers_services(
        self, use_container_restart: bool = False, force: bool = False, recreate: bool = False
    ):
        """Restarts workers and schedule containers"""
        self.worker_coordinator.restart_workers_containers_services(
            use_container_restart=use_container_restart,
            force=force,
            recreate=recreate,
        )

    def apply_upload_limit(self) -> bool:
        """Push each site's effective upload limit to the two places outside the nginx conf.

        Idempotent, and reads the limit off the config rather than taking it as an argument, so the
        create pipeline, ``fm start`` and ``fm update --upload-limit`` apply it the same way. The
        bench's own nginx conf is NOT written here: it is an fm-managed conf, so
        ``ensure_fm_nginx_confs`` owns it and reloads once for whatever changed.

        Both steps are skipped when their target does not exist yet, which is what a bench with no
        sites in it (so no served domain) and a not-yet-provisioned services dir look like.

        EVERY site, not just the one the bench is named after. ``max_file_size`` is per-site data in
        Frappe, and writing only ``self.site_name`` left every site added later on Frappe's built-in
        default while both nginx layers and ``fm info`` advertised the bench's limit: an upload under
        the bench limit but over Frappe's was accepted by nginx and then refused by the app.

        ``bench_config.effective_upload_limit(site)`` is a site's own value if it set one, else the
        bench's, so a site that never opted in still gets a value and one that did keeps it across a
        bench-level ``fm update --upload-limit`` change.

        `max_file_size` is therefore fm-owned inside a file that is otherwise Frappe's, which is
        the one thing here an operator cannot guess: a hand-edited value is reverted on the next
        `fm start`. Announced when it happens (never on a first write, where there was nothing to
        lose) rather than left to be discovered.

        The proxy fragment is per DOMAIN, not per site, so each domain is resolved to the site it is
        recorded under (``get_site_mappings``) and written that site's effective limit. A domain with
        no owning site in that mapping is skipped rather than guessed at the bench default.

        Returns True when something on disk changed, so a caller can reload the global proxy only
        when it needs to. The proxy is shared by every bench, so reloading it on each ``fm start``
        would be a cost paid by benches that changed nothing.
        """
        changed = False

        sites_dir = host_bench_dir(self.path) / "sites"
        for site in self.bench_config.site_names or [self.site_name]:
            site_config = sites_dir / site / "site_config.json"
            if not site_config.is_file():
                continue
            effective_limit = self.bench_config.effective_upload_limit(site)
            wanted_bytes = self._parse_size_to_bytes(effective_limit)
            try:
                current = json.loads(site_config.read_text()).get("max_file_size")
            except (OSError, ValueError):
                current = None
            if current != wanted_bytes:
                self.set_bench_site_config(site, {"max_file_size": wanted_bytes})
                # Said out loud because `site_config.json` is FRAPPE's file, not fm's, and the
                # guard above means this only ever fires over a value someone set by hand. A
                # silent revert on the most-run command is how an operator loses an edit without
                # ever learning which command took it.
                if current is not None:
                    self.output.warning(
                        f"max_file_size on {site} was {current}; reset to {effective_limit} "
                        "from upload_limit in bench_config.toml (change it there, not in site_config.json)"
                    )
                changed = True

        # The global proxy caps the request before bench nginx ever sees it, so the bench conf alone
        # is not enough: whichever limit is lower wins, and a bench with no vhost entry at all gets
        # the proxy's own 1M default no matter what its own nginx allows.
        dropins = ProxyDropins.for_services_path(self.services.path)
        if dropins.vhostd_dir.exists():
            site_mappings = self.bench_config.get_site_mappings()
            for domain in domains_needing_upload_limit(self.domains):
                owning_site = site_mappings.get(domain)
                if owning_site is None:
                    # No site claims this domain (e.g. a wildcard base with nothing resolved under
                    # it): nothing to derive a limit from, so it is left alone rather than guessed
                    # at the bench default.
                    continue
                size = self.bench_config.effective_upload_limit(owning_site).lower()
                # An operator's own directive in this shared file and fm's fragment below cannot
                # coexist in the same nginx server context -- a second `client_max_body_size` is
                # fatal on the next reload even across `include`d files -- so it is claimed (never
                # silently dropped: said out loud) before fm's own copy goes in.
                removed = claim_foreign_upload_limit(dropins.vhostd_dir / domain)
                if removed is not None:
                    changed = True
                    self.output.warning(
                        f"Removed a hand-written client_max_body_size ({removed}) for {domain} from "
                        "the shared proxy config; a second copy in the same context is fatal to nginx. "
                        "Set it with `fmx update --upload-limit` instead so fmx manages it."
                    )
                if dropins.set(domain, "upload-limit", upload_limit_conf(size)):
                    changed = True

        return changed

    def apply_hsts(self) -> bool:
        """Push the primary certificate's ``hsts`` value to every domain's proxy vhost.d file.

        Only the primary certificate is consulted, matching ``export_to_compose_inputs``'s own
        ``HSTS`` env var and the documented contract (there is no per-alias override): one value,
        pushed to every domain the bench serves, the same shape ``apply_upload_limit`` already
        uses for a second bench-wide, proxy-side setting. Called from the same places for the
        same reason -- create, ``fm start`` and site-add all need it live from the moment a
        domain becomes reachable, not just after whatever later start happens to heal it.

        Idempotent (``ProxyDropins.set`` only writes when the fragment actually changed) and a
        no-op before the proxy's vhostd dir exists, which is what a not-yet-provisioned services
        dir looks like.

        Returns True when something on disk changed, so a caller can reload the global proxy only
        when it needs to -- the proxy is shared by every bench.
        """
        dropins = ProxyDropins.for_services_path(self.services.path)
        if not dropins.vhostd_dir.exists():
            return False

        hsts_value = self.bench_config.get_primary_certificate().hsts
        changed = False
        for domain in self.domains:
            if dropins.set(domain, "hsts", hsts_conf(hsts_value)):
                changed = True
        return changed

    def apply_proxy_retry(self) -> bool:
        """Push the `upstream-retry` fragment (`proxy_connect_timeout`/`proxy_next_upstream`,
        see `upstream_retry_conf`) to every domain's proxy vhost.d file.

        Content is constant -- no bench_config input -- so unlike `apply_upload_limit`/
        `apply_hsts` this never changes after the first write; it is still called from the same
        places they are (create, `fm start`, site-add) so an existing bench picks it up the next
        time any of those run, with no migration of its own.

        Idempotent and a no-op before the proxy's vhostd dir exists, same as `apply_hsts`.
        """
        dropins = ProxyDropins.for_services_path(self.services.path)
        if not dropins.vhostd_dir.exists():
            return False

        changed = False
        for domain in self.domains:
            if dropins.set(domain, "upstream-retry", upstream_retry_conf()):
                changed = True
        return changed

    def update_upload_limit(self, upload_limit: str):
        """Change the upload size limit and apply it everywhere it is enforced.

        Args:
            upload_limit: Size string (e.g., "50M", "100M", "1G")

        Raises:
            BenchException: If format is invalid or operation fails
        """
        if not UPLOAD_LIMIT_RE.match(upload_limit):
            raise BenchException(
                self.name,
                message=f"Invalid upload limit format: '{upload_limit}'. Use format like '50M' or '1G'",
            )

        self.bench_config.upload_limit = upload_limit.upper()
        self.save_bench_config()

        # Writes conf/custom/upload-limit.conf from the config just saved, and reloads bench nginx
        # once if it changed. Compose is deliberately NOT regenerated, though `upload_limit` DOES
        # reach one compose input (`export_to_compose_inputs` puts it in the nginx service's
        # CLIENT_MAX_BODY_SIZE): nothing consumes that variable. Enforcement is the three writes
        # below -- the proxy's `vhost.d/<domain>` fragment (ProxyDropins, concern `upload-limit`), the bench's own
        # `custom/upload-limit.conf`, and `max_file_size` in site_config -- so regenerating compose
        # to refresh a variable no template reads would only mark nginx dirty for the next
        # `compose up`, buying a container recreate for nothing.
        self.ensure_fm_nginx_confs()
        self.apply_upload_limit()

        if self.services.is_service_running("nginx-proxy"):
            self.services.nginx_controller.reload()

        self.output.effect(
            f"Upload size limit updated to {upload_limit} "
            f"(site_config: {self._parse_size_to_bytes(upload_limit)} bytes, nginx: {upload_limit.lower()})",
        )

    def _frontend_network_subnet(self) -> str | None:
        """The fm frontend network subnet, from the services compose file (the
        pinned source of truth), falling back to a live network inspect for
        older services composes without an ipam block."""
        try:
            networks = self.services.compose_file_manager.yml.get("networks", {})
            ipam = networks.get("frontend-network", {}).get("ipam", {})
            subnet = (ipam.get("config") or [{}])[0].get("subnet")
            if subnet:
                return str(subnet)
        except Exception:
            pass
        try:
            from frappe_manager.utils.network import detect_running_network

            info = detect_running_network()
            return info.get("subnet_cidr") if info else None
        except Exception:
            return None

    def nginx_conf_serves_per_site(self) -> bool:
        """Whether this bench's rendered nginx conf includes each site's OWN drop-in directory.

        MIGRATION is the mechanism that fixes this, not this probe. `migrate_1_0_0` deletes the
        generated `conf.d/default.conf` so the entrypoint re-renders it from the new image's
        template, and the per-site include ships in that same template. That covers the upgrade
        paths, dev builds included: `1.0.0.dev0` sorts below `1.0.0`, so a bench on a dev build
        re-runs the step rather than being stranded by it. Commands also refuse outright on an
        unmigrated bench (`check_bench_migration_required`).

        What is left is narrow, and it is why this exists. The entrypoint re-renders the conf on
        every nginx boot, but the file it renders lives on a host mount and is read here from the
        host: between restoring a `configs/` directory from an old backup (or hand-editing the file)
        and the next time nginx boots, this reads the old template's conf.

        Worth the branch only because the failure is both SILENT and unsafe: per-site confs written
        against such a conf are included by nothing, the bench-wide conf that WAS gating the site is
        swept, the site serves unprotected, and `fm auth --status` still reports the prompt as on.
        Callers fall back to the bench-wide conf, which every version of the template includes. Same
        trade `fm auth` already makes with its `$fm_upstream_auth` probe of this file, whose remedy
        is also `fm migrate`.

        An absent conf counts as NOT supporting it: nothing is being served yet, and the bench-wide
        fallback is correct under either template, so the safe answer is the compatible one.
        """
        conf = self.path / "configs" / "nginx" / "conf" / "conf.d" / "default.conf"
        if not conf.is_file():
            return False
        # `custom/<something>/*.conf`, as opposed to the bench-wide `custom/*.conf`.
        return bool(re.search(r"include\s+/etc/nginx/custom/[^*\s;]+/\*\.conf\s*;", conf.read_text()))

    def ensure_fm_nginx_confs(self, reload: bool = True) -> None:
        """Materialize the fm-managed bench nginx confs, reloading once when
        anything changed. A no-op when nginx is not up yet; a reload nginx REJECTED
        raises, because the files on disk then describe a state the server is not in.

        reload=False skips the reload attempt (and its "is not running" warning)
        even when nginx.conf already exists: `Bench.start()` passes this, since it
        calls this BEFORE bringing the containers up, so nginx is never running yet
        to reload -- the confs just written apply the moment it boots regardless.

        Only runtime-dependent config lives here. The JSON access-log format is
        static and ships in the nginx image template instead.

        - real-ip: every request reaches bench nginx from the global proxy's
          address on the fm frontend network, so logs, frappe's request_ip and
          per-IP rate limiting otherwise see one IP for the whole internet.
          The frontend network is the only route in (bench nginx publishes no
          ports), so trusting its subnet is safe.
        - auth: one htpasswd file backs both basic auth surfaces. ``auth.web``
          renders a server-context include, which every location inherits, plus
          the realm map that backs ``allow_paths``; ``auth.tools`` is carried by
          the admin tools locations themselves, so a scope change is pushed into
          admin-tools.conf here too. The credentials are minted on the first
          pass that needs them.

        The three auth paths are fm-owned, so they are also removed again once
        no surface wants them, unless the file on disk was hand written.
        real-ip.conf is never removed: it is deliberately left in place when the
        subnet cannot be detected.
        """
        from frappe_manager.site_manager.modules.auth import (
            MAP_CONF_NAME,
            SERVER_CONF_NAME,
            build_auth_map_conf,
            build_server_auth_conf,
            container_htpasswd_path,
            container_site_htpasswd_path,
            htpasswd_name,
            is_fm_auth_conf,
            site_htpasswd_name,
            site_var_suffix,
            tools_htpasswd_name,
            write_htpasswd,
        )
        from frappe_manager.site_manager.modules.realip import build_bench_realip_conf

        conf_dir = self.path / "configs" / "nginx" / "conf"
        wanted: dict[Path, str] = {}
        subnet = self._frontend_network_subnet()
        if subnet:
            wanted[conf_dir / "custom" / "real-ip.conf"] = build_bench_realip_conf(subnet)
        else:
            # Both detection paths swallow their failure, after which real-ip.conf is simply not
            # written and every request in the access log carries the proxy's address instead of
            # the client's -- which also defeats any rate limiting keyed on it.
            self.output.warning(
                "Could not determine fmx's frontend network subnet, so real client IPs are not being "
                "restored: access logs and rate limiting will see the proxy's address for every request."
            )

        # The bench's own client_max_body_size: one directive must end up in every site's server
        # block, because nothing else ever wrote this file at create -- a bench came up on nginx's
        # built-in 1M default while its config advertised 50M, so uploads over 1M were refused with
        # a 413 until someone happened to run `fm update --upload-limit`.
        #
        # `custom/*.conf` is included in EVERY site's server block, and a second
        # `client_max_body_size` in one context is fatal on the next reload even across `include`d
        # files (the same trap `claim_foreign_upload_limit` works around at the proxy layer), so the
        # flat bench-wide file and a per-site file can never coexist: exactly one of the two
        # branches below runs, matching the auth fallback immediately below for the same reason.
        per_site = self.nginx_conf_serves_per_site()
        if per_site:
            for site in self.bench_config.site_names:
                wanted[conf_dir / "custom" / site / "upload-limit.conf"] = upload_limit_conf(
                    self.bench_config.effective_upload_limit(site)
                )
        else:
            # The conf on disk includes only `custom/*.conf`: a per-site file would be written and
            # never read, so the whole bench follows the bench value until `fm migrate` re-renders
            # the conf. Same fallback `fm auth` takes, for the same reason, just below.
            wanted[conf_dir / "custom" / "upload-limit.conf"] = upload_limit_conf(self.bench_config.upload_limit)
            overriding_upload = self.bench_config.sites_with_own_upload_limit()
            if overriding_upload:
                self.output.warning(
                    f"Per-site upload limit on {', '.join(overriding_upload)} is recorded but not "
                    "enforced yet: this bench's nginx conf predates one server block per site, so the "
                    f"whole bench follows the bench's {self.bench_config.upload_limit} until 'fmx migrate' "
                    "re-renders the conf and applies it."
                )

        auth = self.bench_config.auth or AuthConfig()

        # One scope per DISTINCT auth in play: the bench's, shared by every site that has none of
        # its own, plus one per site that overrides it.
        #
        # The web surface renders per-site (`custom/<site>/auth.conf`) for EVERY site, including
        # the ones inheriting the bench's, and nothing bench-wide gates it any more. That is forced,
        # not stylistic: `custom/*.conf` is included in every site's server block, `auth_basic` may
        # not appear twice in one context, so a bench-wide conf beside an overriding site's own
        # would be a config nginx refuses to load at all. Rendering every site from its effective
        # auth keeps exactly one `auth_basic` per block whatever the mix.

        scopes: list[tuple[str, AuthConfig]] = []
        if not per_site:
            # The conf on disk includes only `custom/*.conf`, so per-site files would be written and
            # never read: the site would serve unprotected while fm reported the prompt as on. The
            # bench-wide conf is included by every version of the template.
            scopes.append(("", auth))
            overriding = [s for s in self.bench_config.site_names if (self.bench_config.sites or {}).get(s) and self.bench_config.sites[s].auth is not None]
            if overriding and auth.web is not None:
                self.output.warning(
                    rf"Per-site auth on {', '.join(overriding)} is recorded but not enforced yet: this bench's nginx conf predates one server block per site, so the whole bench follows \[auth]. Run 'fmx migrate' to re-render the conf and apply it."
                )
        else:
            seen_bench = False
            for site in self.bench_config.site_names:
                entry = (self.bench_config.sites or {}).get(site)
                if entry is not None and entry.auth is not None:
                    scopes.append((site, entry.auth))
                elif not seen_bench:
                    seen_bench = True
                    scopes.append(("", auth))

        # `tools` is bench-wide by design (one Adminer and one Mailpit per bench), but it gets its
        # OWN htpasswd: sharing the web surface's file made a web password change silently
        # re-credential an already-protected tools surface.
        tools_wanted = bool(auth.tools and self.bench_config.admin_tools)
        bench_web = any(key == "" and sauth.web for key, sauth in scopes)

        # NOTHING is minted here. A password is created by the command that protects a surface,
        # in that command's own run, so a credential never appears as a side effect of writing
        # nginx config. Minting here existed only to reconcile `AuthConfig.tools` defaulting on,
        # which it no longer does.

        bench_htpasswd = conf_dir / "http_auth" / htpasswd_name(self.name)
        map_conf_path = conf_dir / "conf.d" / MAP_CONF_NAME
        legacy_server_conf = conf_dir / "custom" / SERVER_CONF_NAME

        # Every scope's `geo`/`map` blocks share ONE file: they are http context, so they cannot
        # live in a server block, and one file per scope would be four files nginx reads as one
        # anyway. The suffixed variable names are what keep them apart.
        map_blocks: list[str] = []
        htpasswds: dict[Path, tuple[str, str]] = {}
        by_scope: dict[str, tuple[AuthConfig, str, str]] = {}

        for key, sauth in scopes:
            suffix = site_var_suffix(key) if key else ""
            if key:
                htpasswd_file = conf_dir / "http_auth" / site_htpasswd_name(self.name, key)
                container_path = container_site_htpasswd_path(self.name, key)
            else:
                htpasswd_file = bench_htpasswd
                container_path = container_htpasswd_path(self.name)
            by_scope[key] = (sauth, suffix, container_path)
            if sauth.web:
                if sauth.allow_paths:
                    map_blocks.append(build_auth_map_conf(sauth.allow_paths, sauth.allow_ips, suffix=suffix))
                if sauth.password:
                    htpasswds[htpasswd_file] = (sauth.user, sauth.password)

        if bench_web and auth.password:
            htpasswds[bench_htpasswd] = (auth.user, auth.password)
        if tools_wanted and auth.effective_tools_password:
            htpasswds[conf_dir / "http_auth" / tools_htpasswd_name(self.name)] = (
                auth.effective_tools_user,
                auth.effective_tools_password,
            )

        if not per_site:
            # One conf for the whole bench, at the path every template includes.
            if auth.web:
                wanted[legacy_server_conf] = build_server_auth_conf(
                    container_htpasswd_path(self.name), auth.allow_ips, auth.allow_paths
                )
        else:
            for site in self.bench_config.site_names:
                entry = (self.bench_config.sites or {}).get(site)
                key = site if (entry is not None and entry.auth is not None) else ""
                scope = by_scope.get(key)
                if scope is None or not scope[0].web:
                    continue
                sauth, suffix, container_path = scope
                wanted[conf_dir / "custom" / site / SERVER_CONF_NAME] = build_server_auth_conf(
                    container_path, sauth.allow_ips, sauth.allow_paths, suffix=suffix
                )

        if map_blocks:
            wanted[map_conf_path] = "".join(map_blocks)

        changed = False

        for path, (user, password) in htpasswds.items():
            changed |= write_htpasswd(path, user, password)

        # Sweep what no scope wants any more: the per-site confs, the pre-per-site bench-wide conf
        # every existing bench has on disk, the map, and each stale htpasswd. All fm-owned, so all
        # removable -- but only when fm wrote them, which the marker says.
        stale: list[Path] = [legacy_server_conf, map_conf_path]
        custom_dir = conf_dir / "custom"
        if custom_dir.is_dir():
            stale += [d / SERVER_CONF_NAME for d in custom_dir.iterdir() if d.is_dir()]
        swept: list[Path] = []
        for path in stale:
            if path in wanted or not path.exists():
                continue
            if not is_fm_auth_conf(path.read_text()):
                continue
            path.unlink()
            swept.append(path)
            changed = True

        # The flat file and the per-site files can never coexist (see above), so whichever shape
        # lost the branch this pass must be swept, or the next write is the fatal duplicate. Scoped
        # to fm's own shape (`_is_fm_upload_limit_conf`), not a marker: every bench's flat file
        # predates one existing, so a marker added only going forward would never match it.
        upload_limit_stale: list[Path] = [conf_dir / "custom" / "upload-limit.conf"]
        if custom_dir.is_dir():
            upload_limit_stale += [d / "upload-limit.conf" for d in custom_dir.iterdir() if d.is_dir()]
        for path in upload_limit_stale:
            if path in wanted or not path.exists():
                continue
            if not _is_fm_upload_limit_conf(path.read_text()):
                continue
            path.unlink()
            swept.append(path)
            changed = True

        http_auth_dir = conf_dir / "http_auth"
        if http_auth_dir.is_dir():
            for path in http_auth_dir.iterdir():
                if path.is_file() and path not in htpasswds:
                    path.unlink()
                    swept.append(path)
                    changed = True

        if swept:
            # Files deleted from the operator's disk, including their htpasswds, with nothing said
            # at any level: "which command removed custom/<site>/auth.conf?" had no answer.
            self.output.info(f"Removed {len(swept)} stale nginx file(s): {', '.join(p.name for p in swept)}")

        for path, content in wanted.items():
            if path.exists() and path.read_text() == content:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            changed = True

        # The tool locations carry per-location auth that follows from BOTH surfaces, so an auth
        # change has to re-render them. Keyed on any of them existing rather than the old single
        # shared file: the locations are one file per routed site now.
        tool_confs = [conf_dir / "custom" / s / "admin-tools.conf" for s in self.bench_config.site_names]
        tool_confs.append(conf_dir / "custom" / "admin-tools.conf")
        if self.bench_config.admin_tools and any(p.exists() for p in tool_confs):
            try:
                before = {p: p.read_text() for p in tool_confs if p.exists()}
                self.admin_tools.save_nginx_location_config()
                after = {p: p.read_text() for p in tool_confs if p.exists()}
                changed = changed or after != before
            except Exception as e:
                # The swallow hid two things: the conf may be half-written, and `changed` stays
                # False so the reload below never runs. Both surface as /adminer or /mailpit 404
                # after an auth change, with nothing in the log either.
                self.output.warning(
                    f"Could not re-render the admin tools nginx config ({e}); "
                    "/adminer and /mailpit may not reflect this change until the bench is restarted."
                )

        if changed:
            # The confs and the htpasswd are already on disk, so a reload that did not happen
            # leaves nginx serving the PREVIOUS config: for `fm auth --protect` that means the
            # site keeps answering unauthenticated while the command reports it protected.
            #
            # A bench that has never started has no `nginx.conf` on this host mount at all --
            # its entrypoint writes that file the first time the container boots -- so nothing is
            # being served and there is no stale config to warn about. `reload=False` (from
            # `Bench.start()`) is the same situation by caller's own knowledge instead of a file
            # check: it is about to bring the containers up itself, so nginx is never running yet
            # to reload either way. Calling reload() in both cases would only print "Reloading
            # bench nginx" and then "bench nginx is not running" about a bench nothing is
            # actually wrong with, so skip it outright; the confs just written apply the next
            # time nginx boots. Every OTHER caller keeps both lines below: its "not running"
            # really did run once, and might really be serving something stale.
            if not reload or not (conf_dir / "nginx.conf").exists():
                self.logger.debug(
                    f"Skipping bench nginx reload; fm nginx confs apply next time it starts: {self.name}",
                    extra_fields={"operation": "nginx_confs_ensure", "bench_name": self.name},
                )
            else:
                try:
                    reloaded = self.bench_nginx_controller.reload()
                except Exception as e:
                    # A reload that errored means nginx was reachable but would not take the
                    # config, and nginx.conf exists here, so it really is still serving the
                    # previous one.
                    raise BenchException(
                        self.name,
                        message=f"nginx rejected the updated configuration and is still serving the previous one: {e}",
                    ) from e
                else:
                    if not reloaded:
                        # The nginx container is not running, so nothing is being served with the stale
                        # config; the files are in place and apply when it next starts.
                        self.logger.debug(
                            f"Bench nginx is not running; fm nginx confs apply on next start: {self.name}",
                            extra_fields={"operation": "nginx_confs_ensure", "bench_name": self.name},
                        )

    def _parse_size_to_bytes(self, size_str: str) -> int:
        """
        Convert size string (e.g., '50M', '1G') to bytes for Frappe site_config.json.

        Args:
            size_str: Size string (e.g., "50M", "1G")

        Returns:
            Size in bytes (integer)

        Raises:
            BenchException: If format is invalid

        Examples:
            "50M" -> 52428800 (50 * 1024 * 1024)
            "1G"  -> 1073741824 (1 * 1024 * 1024 * 1024)
        """
        import re

        match = re.match(r"^(\d+)([MG])$", size_str, re.IGNORECASE)
        if not match:
            raise BenchException(
                self.name,
                message=f"Invalid size format: '{size_str}'. Expected format: <number><unit> (e.g., '50M', '1G')",
            )

        value = int(match.group(1))
        unit = match.group(2).upper()

        if unit == "M":
            return value * 1024 * 1024
        if unit == "G":
            return value * 1024 * 1024 * 1024

        # Should never reach here due to regex validation
        raise BenchException(self.name, message=f"Unsupported unit: {unit}")

    def get_available_services(self) -> list[str]:
        """
        Get all available services from all compose files.

        Dynamically discovers services from:
        - docker-compose.yml (main services: frappe, nginx, redis, etc.)
        - docker-compose.workers.yml (workers: schedule, default-worker, short-worker, long-worker, custom workers)
        - docker-compose.admin-tools.yml (admin tools: adminer, mailpit)

        Returns:
            List of available service names across all compose files
        """
        services = []

        if self.compose_file_manager.compose_path.exists():
            services.extend(self.compose_file_manager.get_services_list())

        workers_compose_path = self.path / "docker-compose.workers.yml"
        if workers_compose_path.exists():
            services.extend(self.workers.compose_file_manager.get_services_list())

        admin_tools_compose_path = self.path / "docker-compose.admin-tools.yml"
        if admin_tools_compose_path.exists():
            services.extend(self.admin_tools.compose_file_manager.get_services_list())

        return services
