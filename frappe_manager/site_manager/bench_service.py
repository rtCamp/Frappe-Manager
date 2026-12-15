from pathlib import Path

from frappe_manager import CLI_BENCH_CONFIG_FILE_NAME, CLI_DEFAULT_DELIMETER
from frappe_manager.docker import ComposeFile, DockerClient
from frappe_manager.logger import bind, get_logger, set_context
from frappe_manager.output_manager import OutputHandler, get_global_output_handler
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.site_manager.bench_config import BenchConfig, FMBenchEnvType
from frappe_manager.site_manager.modules.leftovers import check_leftovers
from frappe_manager.site_manager.modules.public_scheme import (
    host_has_trusted_front,
    host_proxy_state,
    public_scheme,
    public_url,
)
from frappe_manager.site_manager.site import Bench
from frappe_manager.ssl_manager import SUPPORTED_SSL_TYPES
from frappe_manager.utils.site import host_bench_dir

# `fm list` is the overview, `fm info` the detail view and `--json` the complete record, so the card
# names the sites an operator can address and stops at three: the names ARE the payload here (they
# are the second half of every `BENCH/SITE` address), while a bench serving more than a handful is
# read with `fm info`. Three is the limit the info card's own `_compact_list` already uses.
_SITES_SHOWN_IN_LIST = 3


def _sites_fact(sites: list[str]) -> str:
    """The ``sites`` card row for one bench: primary first, truncated, ``none`` when there are none."""
    if not sites:
        # A real state, not missing data: `--bench-only` creates a bench with no site in it, and
        # deleting the last site leaves one. Saying so is the point of the row.
        return "[fm.muted]none[/fm.muted]"
    shown = ", ".join(sites[:_SITES_SHOWN_IN_LIST])
    extra = len(sites) - _SITES_SHOWN_IN_LIST
    return f"{shown} [fm.muted]+{extra}[/fm.muted]" if extra > 0 else shown


def _domain_has_certificate(config, domain: str) -> bool:
    """A live (non-``none``) certificate entry names ``domain`` exactly -- an alias with no
    entry of its own is not covered by a sibling site's certificate. ``getattr`` (not
    ``config.certificate_for``): the direct list is enough here and keeps a mocked ``config``
    lacking ``ssl_certificates`` reading as uncertified rather than raising."""
    return any(
        cert.domain == domain and cert.ssl_type != SUPPORTED_SSL_TYPES.none
        for cert in getattr(config, "ssl_certificates", None) or []
    )


class BenchService:
    """
    Service layer for bench operations.

    Provides high-level operations for managing benches without exposing
    internal implementation details to the CLI layer.

    Attributes:
        benches_directory: Root directory containing all benches
        services: Global services manager instance
        verbose: Whether to enable verbose output

    Example:
        >>> service = BenchService(CLI_BENCHES_DIRECTORY, services_manager)
        >>> bench = service.get_bench("mysite.localhost")
        >>> benches = service.list_benches()
    """

    def __init__(
        self,
        benches_directory: Path,
        services: ServicesManager,
        verbose: bool = False,
        output_handler: OutputHandler | None = None,
    ):
        """
        Initialize bench service.

        Args:
            benches_directory: Path to directory containing benches
            services: Global services manager
            verbose: Enable verbose output
            output_handler: Handler for output operations
        """
        self.benches_directory = benches_directory
        self.services = services
        self.verbose = verbose
        self.output = output_handler or get_global_output_handler()
        self.logger = get_logger(component="bench_service")

    def get_bench(
        self,
        bench_name: str,
        start_workers_if_stopped: bool = False,
        start_admin_tools_if_stopped: bool = False,
    ) -> Bench:
        """Get a bench instance by name.

        The two start flags default OFF and are named for what they do: they reach `compose.up`,
        so asking for them starts containers. They defaulted ON here, which made merely obtaining
        a bench a mutating act -- safe only because nearly every caller in the tree goes through
        `Bench.get_object`, whose own default was already off.
        """
        return Bench.get_object(
            bench_name=bench_name,
            services=self.services,
            start_workers_if_stopped=start_workers_if_stopped,
            start_admin_tools_if_stopped=start_admin_tools_if_stopped,
            verbose=self.verbose,
            output_handler=self.output,
        )

    def create_bench(
        self,
        bench_name: str,
        bench_config: BenchConfig,
        bench_only: bool = False,
        remove_on_failure: bool = False,
        skip_version_check: bool = False,
        drop_provisioned_db: bool | None = None,
    ) -> Bench:
        """
        Create a new bench.

        Handles all the setup for creating a new bench including:
        - Creating directory structure
        - Initializing docker compose files
        - Creating bench instance
        - Running bench creation process

        Args:
            bench_name: Name for the new bench
            bench_config: Configuration for the bench
            bench_only: Build the bench and stop, with no site in it
            remove_on_failure: If True, a failed create removes the bench directory and its
                containers without prompting instead of asking or declining. Never touches a
                schema on an external database host.

        Returns:
            Created Bench instance

        Example:
            >>> config = BenchConfig(name="site.localhost", ...)
            >>> bench = service.create_bench("site.localhost", config)
        """
        bench_path = self.benches_directory / bench_name
        compose_path = bench_path / "docker-compose.yml"

        compose_file_manager = ComposeFile(compose_path)
        docker_client = DockerClient(compose_file_path=compose_path, output=self.output)

        set_context(bench=bench_name, operation="create")
        bench = Bench(
            path=bench_path,
            name=bench_name,
            bench_config=bench_config,
            compose_file_manager=compose_file_manager,
            docker_client=docker_client,
            services=self.services,
            verbose=self.verbose,
            output_handler=self.output,
        )

        bench.create(
            bench_only=bench_only,
            remove_on_failure=remove_on_failure,
            skip_version_check=skip_version_check,
            drop_provisioned_db=drop_provisioned_db,
        )
        return bench

    def delete_bench(
        self,
        bench_name: str,
        yes: bool = False,
        delete_fm_managed_db: bool | None = None,
    ) -> bool:
        """Resolve the bench, then hand it to the one removal sequence.

        `--yes` used to be a second copy of that sequence here, differing only in skipping the
        confirmation. It is now `prompt=False` on the one implementation.

        Falls back to `_create_cleanup_bench` on ANY failure to load the real config, not only a
        missing file: a `bench_config.toml` that EXISTS but will not parse used to crash this
        command outright instead of reaching the cleanup path that exists for exactly this -- the
        bench most in need of being deletable is the one whose config is broken.
        """
        try:
            bench = self.get_bench(bench_name, start_workers_if_stopped=False, start_admin_tools_if_stopped=False)
        except Exception:
            bench = self._create_cleanup_bench(bench_name)

        removed = bench.remove_bench(delete_fm_managed_db=delete_fm_managed_db, prompt=not yes)

        if removed:
            # Asked again HERE because this command is what changed the answer. The entrypoint's
            # reconcile ran before the removal, when the bench was still on disk, so deleting the
            # last postgres site always left its server running until some unrelated command
            # happened to run. `fm create` reconciles at the same point and for the same reason:
            # the scan reads sites on disk, so only the command that moved them knows when to ask.
            self.services.reconcile_database_services()

        return removed

    def discover_benches(self) -> dict[str, Path]:
        """
        Discover all benches in the benches directory.

        Returns:
            Dictionary mapping bench names to their docker-compose.yml paths

        Example:
            >>> benches = service.discover_benches()
            >>> print(f"Found {len(benches)} benches")
        """
        benches = {}

        if not self.benches_directory.exists():
            return benches

        for bench_dir in self.benches_directory.iterdir():
            if not bench_dir.is_dir():
                continue

            bench_name = bench_dir.name
            compose_file = bench_dir / "docker-compose.yml"

            if compose_file.exists():
                benches[bench_name] = compose_file

        return benches

    def count_benches(self) -> dict:
        """Cheap ``{"total": N, "running": N}`` for ``fm services info``: a session's first call,
        so it must stay fast whatever is on the host.

        ``total`` comes from ``discover_benches``, the same directory scan ``list_benches_data``
        is built on: a bench whose ``bench_config.toml`` cannot even be parsed still has a
        directory and still counts, exactly the degrade-not-raise rule that scan exists for.
        ``running`` never opens a config or asks docker about one bench at a time -- one
        ``docker ps`` across every fm container on the host, matched back to each bench by its
        name prefix, the same naming contract ``get_container_name_prefix`` builds and
        ``fm self uninstall`` already scans the same way.
        """
        from frappe_manager.utils.helpers import get_container_name_prefix
        from frappe_manager.utils.uninstall import BENCH_OBJECT_PREFIX

        names = list(self.discover_benches())
        if not names:
            return {"total": 0, "running": 0}

        states = self.services.docker_client.container_states(BENCH_OBJECT_PREFIX)
        running = sum(
            1
            for name in names
            if any(
                state == "running"
                for container, state in states.items()
                if container.startswith(get_container_name_prefix(name) + CLI_DEFAULT_DELIMETER)
            )
        )
        return {"total": len(names), "running": running}

    def get_bench_names(self) -> list[str]:
        """
        Get list of all bench names.

        Returns:
            List of bench names

        Example:
            >>> names = service.get_bench_names()
            >>> for name in names:
            ...     bench = service.get_bench(name)
        """
        return list(self.discover_benches().keys())

    def list_benches_data(self) -> list[dict]:
        """Collect per-bench facts for ``fm list`` (single source for table + --json).

        Cheap host-side reads (config, apps.txt) plus one docker liveness check per
        bench. A bench with a broken/missing config is still listed, with ``error``.
        """
        rows: list[dict] = []
        for bench_name in self.discover_benches():
            try:
                # Scoped: the bench tag applies to this bench's own records only
                # (incl. the liveness check's subprocess traces), not to whatever
                # the invocation logs after the loop.
                with bind(bench=bench_name):
                    bench = self.get_bench(bench_name, start_workers_if_stopped=False, start_admin_tools_if_stopped=False)
                    config = bench.bench_config

                    apps_txt = host_bench_dir(bench.path) / "sites" / "apps.txt"
                    if apps_txt.exists():
                        apps = [n.strip() for n in apps_txt.read_text().splitlines() if n.strip()]
                    else:
                        apps = [a.name for a in config.apps_list]

                    deployments = config.deployments
                    bench_has_leftovers = check_leftovers(bench, check_python=False).any
                    rows.append(
                        {
                            "name": bench.name,
                            # `[sites]` is the record of what a bench serves, so an EMPTY table means
                            # zero sites (a `--bench-only` bench, or the last site deleted), not one
                            # site named after the bench: `site_names` answers with the bench's own
                            # name there, which is its mid-create fallback, and a siteless bench
                            # would then be listed as serving a site that does not exist. Never
                            # `primary_site`, which RAISES when several sites are recorded and none
                            # is named after the bench: that would drop the row of a bench whose
                            # only fault is being multi-site, and `fm list` must show every bench.
                            "sites": config.site_names if config.sites else [],
                            "status": "active" if bench.running else "inactive",
                            "runtime": config.runtime.value,
                            "environment": config.environment_type.value,
                            "apps": apps,
                            "deployed_image": (
                                deployments.current.app_image if deployments and deployments.current else None
                            ),
                            # Read the same way `fm info` reads it (the running web container's
                            # own image), not re-derived from `deployed_image`: a mount-runtime
                            # bench has no deployment record at all, so that field is always null
                            # there even though the containers are on a real image.
                            "running_image": bench.info_display.get_running_image()[0],
                            "previous_image": (
                                deployments.previous.app_image if deployments and deployments.previous else None
                            ),
                            "base_image": config.base_image,
                            # A switch left half-done: workers suspended, maintenance page up, only
                            # `fmx switch` (finish/go back/--dismiss) clears it. Read with getattr:
                            # `in_progress` is extra="allow" territory until the deploy-record side
                            # of this work lands.
                            "parked": getattr(deployments, "in_progress", None) is not None,
                            # A site create a kill or a caught failure stopped after `new-site`
                            # ran (`[site_creation]`); `fmx delete BENCH/SITE` is the one way out.
                            # getattr: a config double in tests, or a bench saved before this field
                            # existed, may not carry it.
                            "unfinished_create": (
                                site_creation.site if (site_creation := getattr(config, "site_creation", None)) else None
                            ),
                            "leftovers": bench_has_leftovers,
                            "apps_from": config.apps_from,
                            # The certificate check backing the printed URL's scheme (see
                            # `list_benches_view`); `public_scheme` also needs whether a trusted
                            # front is configured, which is host-wide and read once there.
                            #
                            # Against every SITE the bench serves, never the bench NAME: a bench
                            # called `shop` serves `shop.localhost`, so matching the name reported
                            # `has_certificate: false` on a bench whose certificate was measurably
                            # live and whose own `fmx info` said https.
                            "has_certificate": any(
                                _domain_has_certificate(config, site) for site in (config.site_names if config.sites else [])
                            ),
                            # Every alias across the bench's sites. `fm list` is the overview, so it
                            # names the extra hostnames without saying which site each serves; the
                            # attribution is `fm info`'s job, the same split the `sites` row uses.
                            "alias_domains": [d for d in config.domains if d not in set(config.site_names)],
                            "developer_mode": config.developer_mode,
                            "admin_tools": config.admin_tools,
                            "restart_policy": config.restart_policy.value,
                            "path": str(bench.path),
                            "error": None,
                        }
                    )
            except Exception as e:
                # Every way a single bench's config can fail to load (absent file, invalid
                # TOML, schema violation) belongs in that bench's own row: `fm list` is the
                # operator's overview and must keep showing every OTHER bench.
                if isinstance(e, FileNotFoundError):
                    # `.path` first: BenchConfigNotFoundError chains explicitly rather than
                    # through FileNotFoundError.__init__, so `.filename` is None on exactly the
                    # case this row exists for, and the row read "not found at None".
                    missing = getattr(e, "path", None) or e.filename
                    error = f"bench config not found at {missing}"
                else:
                    error = f"bench config unreadable: {e}"
                rows.append(
                    {
                        "name": bench_name,
                        "status": "unknown",
                        "error": error,
                        "path": str(self.benches_directory / bench_name),
                    }
                )
        return rows

    def list_benches_view(self):
        """Card-per-bench view for ``fm list``.

        A table forces every fact to compete for horizontal space (truncated
        tags/paths); record cards give each fact its own wrapping line, so
        adding facts scales vertically. Returns a rich renderable, or None
        when no benches exist.
        """
        self.output.change_head("Generating bench list")

        rows = self.list_benches_data()
        if not rows:
            self.output.stop()
            self.output.print(
                "Seems like you haven't created any sites yet. "
                "To create a bench, use the command: 'fmx create <benchname>'.",
                emoji_code=":white_check_mark:",
            )
            return None

        from frappe_manager.output_manager import railcard

        # Host-wide, so read once for the whole list rather than per row (see `public_scheme`):
        # a trusted front and the published ports are facts about this host's proxy, not about
        # any one bench.
        has_trusted_front = host_has_trusted_front(Path(self.services.proxy_storage.dirs.confd.host))
        _, http_port, https_port = host_proxy_state()

        items: list[railcard.Card] = []
        for row in rows:
            if row.get("error"):
                self.output.warning(f"[fm.error][fm.name]{row['name']}[/fm.name][/fm.error] : {row['error']}")
                continue

            active = row["status"] == "active"
            scheme = public_scheme(row.get("has_certificate", False), has_trusted_front)
            card = railcard.Card(
                row["name"],
                railcard.bench_meta(
                    active,
                    row["runtime"],
                    row["environment"],
                    row["restart_policy"],
                    parked=row.get("parked", False),
                    unfinished=bool(row.get("unfinished_create")),
                    leftovers=row.get("leftovers", False),
                ),
                active,
                link=public_url(row["name"], scheme, http_port, https_port),
            )
            card.fact("sites", _sites_fact(row["sites"]))
            card.fact("apps", ", ".join(row["apps"]) or "-")
            if row["deployed_image"]:
                card.fact("image", row["deployed_image"])
            if row["base_image"]:
                card.fact("base", row["base_image"])
            if row["apps_from"]:
                card.fact("apps from", row["apps_from"])
            if row["alias_domains"]:
                card.fact("domains", ", ".join(row["alias_domains"]))
            card.fact("dir", f"[fm.muted]{row['path']}[/fm.muted]")
            items.append(card)

        self.output.stop()
        return railcard.cards(items)

    def _create_cleanup_bench(self, bench_name: str) -> Bench:
        """
        Create a minimal bench instance for cleanup purposes.

        Used when bench config is missing but we need to clean up containers/files.

        Args:
            bench_name: Name of bench to clean up

        Returns:
            Minimal Bench instance
        """
        import os

        bench_path = self.benches_directory / bench_name
        compose_path = bench_path / "docker-compose.yml"

        compose_file_manager = ComposeFile(compose_path)
        docker_client = DockerClient(compose_file_path=compose_path, output=self.output)

        fake_config = BenchConfig(
            name=bench_name,
            userid=os.getuid(),
            usergroup=os.getgid(),
            apps_list=[],
            developer_mode=False,
            admin_tools=False,
            admin_pass="pass",
            environment_type=FMBenchEnvType.dev,
            root_path=bench_path / CLI_BENCH_CONFIG_FILE_NAME,
            github_token=None,
            use_uv=True,
            python_version=None,
            node_version=None,
            db_name=None,
            schema=None,
        )

        set_context(bench=bench_name, operation="cleanup")
        return Bench(
            path=bench_path,
            name=bench_name,
            bench_config=fake_config,
            compose_file_manager=compose_file_manager,
            docker_client=docker_client,
            services=self.services,
            start_workers_if_stopped=False,
            start_admin_tools_if_stopped=False,
            verbose=self.verbose,
            output_handler=self.output,
        )
