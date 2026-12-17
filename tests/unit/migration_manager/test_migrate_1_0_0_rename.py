"""v1.0.0 rename cutover: the compose rewrite and the db_host rewrite.

The decisions defended here are the ones whose failure mode is data loss or a dark host:

* Subnets must travel UNCHANGED through the network rename: bench `real-ip.conf` trusts
  the frontend subnet, and a drifted subnet silently mislabels every visitor.
* A named-volume datadir (not mac-only -- a legacy Linux install can carry one too) must
  keep pointing compose at the COPIED data via an explicit `name:`; a bare key rename makes
  docker create a fresh empty volume, which an unprivileged mariadb entrypoint cannot even
  initialize.
* Only the exact `db_host: global-db` is rewritten: an external endpoint (RDS, IP) is
  someone else's server and must never be touched.
* The rewrite is idempotent, because dev builds re-run migrations.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import tomlkit
from ruamel.yaml import YAML

from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.migration_manager.backup_manager import BackupManager
from frappe_manager.migration_manager.migration_exceptions import MigrationExceptionInBench, TerminalRollbackFailure
from frappe_manager.migration_manager.migrations import migrate_1_0_0 as migrate_mod
from frappe_manager.migration_manager.migrations.migrate_1_0_0 import (
    MigrationV100,
    _add_site_network_aliases,
    _attach_frontend_network,
    rewrite_compose_for_rename,
)

SERVICES_COMPOSE = """\
services:
  global-db:
    container_name: fm_global-db
    image: mariadb:11.8
    volumes:
      - fm-global-db-data:/var/lib/mysql
      - ./mariadb/conf:/etc/mysql
    networks:
        - global-backend-network
  global-nginx-proxy:
    container_name: fm_global-nginx-proxy
    image: jwilder/nginx-proxy:1.11
    networks:
      - global-frontend-network

networks:
  global-frontend-network:
    name: fm-global-frontend-network
    ipam:
      config:
      - subnet: '10.7.0.0/16'
  global-backend-network:
    name: fm-global-backend-network
    ipam:
      config:
      - subnet: '10.8.0.0/16'

volumes:
  fm-global-db-data:
"""

BENCH_COMPOSE = """\
services:
  frappe:
    networks:
      site-network:
        aliases:
          - frappe-site
      global-backend-network:
      global-frontend-network:
  nginx:
    networks:
      site-network:
        aliases:
          - nginx-site
      global-frontend-network:

networks:
  site-network:
    name: fm__shop__site-network
  global-frontend-network:
    name: fm-global-frontend-network
    external: true
  global-backend-network:
    name: fm-global-backend-network
    external: true
"""


def _load(text: str):
    return YAML().load(text)


class TestServicesComposeRewrite:
    def test_services_containers_networks_and_volume_are_renamed(self):
        data = _load(SERVICES_COMPOSE)

        assert rewrite_compose_for_rename(data) is True

        services = data["services"]
        assert set(services) == {"mariadb", "nginx-proxy"}
        assert services["mariadb"]["container_name"] == "fm_mariadb"
        assert services["nginx-proxy"]["container_name"] == "fm_nginx-proxy"
        assert services["mariadb"]["networks"] == ["backend-network"]
        assert services["nginx-proxy"]["networks"] == ["frontend-network"]
        assert data["networks"]["frontend-network"]["name"] == "fm-frontend-network"
        assert data["networks"]["backend-network"]["name"] == "fm-backend-network"

    def test_subnets_travel_unchanged(self):
        """The frontend subnet is what every bench's real-ip.conf trusts."""
        data = _load(SERVICES_COMPOSE)

        rewrite_compose_for_rename(data)

        assert data["networks"]["frontend-network"]["ipam"]["config"][0]["subnet"] == "10.7.0.0/16"
        assert data["networks"]["backend-network"]["ipam"]["config"][0]["subnet"] == "10.8.0.0/16"

    def test_the_data_volume_is_renamed_and_pinned_to_the_copied_name(self):
        """A bare key rename would make docker create a fresh EMPTY volume; the explicit
        `name:` is what points compose at the data the migration copied."""
        data = _load(SERVICES_COMPOSE)

        rewrite_compose_for_rename(data)

        assert data["services"]["mariadb"]["volumes"][0] == "mariadb-data:/var/lib/mysql"
        assert data["services"]["mariadb"]["volumes"][1] == "./mariadb/conf:/etc/mysql"
        assert data["volumes"] == {"mariadb-data": {"name": "fm-mariadb-data"}}

    def test_rewrite_is_idempotent(self):
        data = _load(SERVICES_COMPOSE)
        rewrite_compose_for_rename(data)
        snapshot = json.dumps(data, default=str)

        assert rewrite_compose_for_rename(data) is False
        assert json.dumps(data, default=str) == snapshot


# Measured on a real 0.20.0 bench: only nginx is on the frontend network there, and the bench
# reaches its own site through the site-name alias nginx publishes.
PRE_1_0_0_BENCH_COMPOSE = """\
services:
  frappe:
    image: ghcr.io/rtcamp/frappe-manager-frappe:v0.20.0
    networks:
      site-network:
      backend-network:
  nginx:
    image: ghcr.io/rtcamp/frappe-manager-nginx:v0.20.0
    networks:
      site-network:
        aliases:
          - shop.localhost
      frontend-network:
  socketio:
    image: ghcr.io/rtcamp/frappe-manager-frappe:v0.20.0
    networks:
      site-network:
  redis-cache:
    image: redis:8-alpine
    networks:
      site-network:
"""


class TestSiteNetworkAliases:
    def test_each_service_gains_the_alias_the_1_0_0_nginx_template_resolves(self):
        """Without these the 1.0.0 nginx image dies on `host not found in upstream
        "frappe-site"` and the whole bench serves 503."""
        data = _load(PRE_1_0_0_BENCH_COMPOSE)

        assert _add_site_network_aliases(data["services"]) is True

        services = data["services"]
        assert services["frappe"]["networks"]["site-network"]["aliases"] == ["frappe-site"]
        assert services["socketio"]["networks"]["site-network"]["aliases"] == ["socketio-site"]

    def test_an_existing_alias_is_kept(self):
        """The bench's own site name is published there; dropping it breaks self-calls."""
        data = _load(PRE_1_0_0_BENCH_COMPOSE)

        _add_site_network_aliases(data["services"])

        assert data["services"]["nginx"]["networks"]["site-network"]["aliases"] == ["shop.localhost", "nginx-site"]

    def test_a_service_with_no_alias_of_its_own_is_left_alone(self):
        data = _load(PRE_1_0_0_BENCH_COMPOSE)

        _add_site_network_aliases(data["services"])

        assert data["services"]["redis-cache"]["networks"]["site-network"] is None

    def test_adding_aliases_is_idempotent(self):
        data = _load(PRE_1_0_0_BENCH_COMPOSE)
        _add_site_network_aliases(data["services"])
        snapshot = json.dumps(data, default=str)

        assert _add_site_network_aliases(data["services"]) is False
        assert json.dumps(data, default=str) == snapshot


class TestFrontendNetworkAttach:
    def test_backend_services_join_the_proxy_network_and_point_their_domains_at_it(self):
        """1.0.0 reaches a bench's own site through the proxy. A migrated bench survives only on
        the site-name alias its nginx publishes, and the next `generate_compose` REPLACES that
        list -- after which every server-side self-call times out while public traffic is fine."""
        data = _load(PRE_1_0_0_BENCH_COMPOSE)

        assert _attach_frontend_network(data, ["shop.localhost:10.1.0.2"]) is True

        for name in ("frappe", "socketio"):
            assert "frontend-network" in data["services"][name]["networks"]
            assert data["services"][name]["extra_hosts"] == ["shop.localhost:10.1.0.2"]
        assert data["networks"]["frontend-network"]["name"] == "fm-frontend-network"
        assert data["networks"]["frontend-network"]["external"] is True

    def test_redis_stays_off_the_proxy_network(self):
        """Only what the 1.0.0 template attaches: redis has no business reaching the proxy."""
        data = _load(PRE_1_0_0_BENCH_COMPOSE)

        _attach_frontend_network(data, ["shop.localhost:10.1.0.2"])

        assert "frontend-network" not in (data["services"]["redis-cache"]["networks"] or {})

    def test_attaching_is_idempotent(self):
        data = _load(PRE_1_0_0_BENCH_COMPOSE)
        _attach_frontend_network(data, ["shop.localhost:10.1.0.2"])
        snapshot = json.dumps(data, default=str)

        assert _attach_frontend_network(data, ["shop.localhost:10.1.0.2"]) is False
        assert json.dumps(data, default=str) == snapshot

    def test_no_proxy_address_means_membership_without_a_hosts_entry(self):
        """A proxy that is down yields no IP; joining the network is still correct, and writing
        a stale or empty address never is."""
        data = _load(PRE_1_0_0_BENCH_COMPOSE)

        assert _attach_frontend_network(data, []) is True
        assert "extra_hosts" not in data["services"]["frappe"]


class TestBenchComposeRewrite:
    def test_mapping_form_networks_and_external_declarations_are_renamed(self):
        data = _load(BENCH_COMPOSE)

        assert rewrite_compose_for_rename(data) is True

        frappe = data["services"]["frappe"]["networks"]
        assert list(frappe) == ["site-network", "backend-network", "frontend-network"]
        # the site network and its aliases are not fm's rename to make
        assert frappe["site-network"]["aliases"] == ["frappe-site"]
        nets = data["networks"]
        assert nets["frontend-network"]["name"] == "fm-frontend-network"
        assert nets["frontend-network"]["external"] is True
        assert nets["backend-network"]["name"] == "fm-backend-network"
        assert nets["site-network"]["name"] == "fm__shop__site-network"


LEGACY_EXTERNAL_SERVICES_COMPOSE = """\
services:
  global-nginx-proxy:
    container_name: fm_global-nginx-proxy
    networks:
      global-frontend-network:
        ipv4_address: 10.0.1.2

networks:
  global-frontend-network:
    name: fm-global-frontend-network
    external: true
    ipam:
      config:
      - subnet: '10.1.0.0/16'
  global-backend-network:
    name: fm-global-backend-network
    external: true
"""


class TestServicesNetworkOwnershipNormalization:
    """Legacy installs marked the shared networks `external` in the SERVICES compose too,
    leaving them with no owner: nothing recreated them after the rename deleted them, and
    compose ignores ipam on an external network, so that block was free to rot (this very
    fixture: a proxy pinned at 10.0.1.2 beside a claimed 10.1.0.0/16)."""

    def _migration(self):
        m = MigrationV100(output_handler=MagicMock())
        # daemon truth captured before deletion; deliberately different from the rotten
        # compose ipam, because the daemon is the side that must win
        m._old_subnets = {"frontend-network": "10.0.0.0/16", "backend-network": None}
        return m

    def test_external_is_dropped_and_the_daemon_subnet_wins(self):
        data = _load(LEGACY_EXTERNAL_SERVICES_COMPOSE)
        m = self._migration()

        rewrite_compose_for_rename(data)
        m._normalize_services_networks(data)

        front = data["networks"]["frontend-network"]
        assert "external" not in front
        assert front["name"] == "fm-frontend-network"
        assert front["ipam"]["config"][0]["subnet"] == "10.0.0.0/16"
        # the proxy's pinned address is untouched; it lives inside the daemon subnet
        assert data["services"]["nginx-proxy"]["networks"]["frontend-network"]["ipv4_address"] == "10.0.1.2"

    def test_no_daemon_capture_keeps_the_compose_ipam_but_still_takes_ownership(self):
        data = _load(LEGACY_EXTERNAL_SERVICES_COMPOSE)
        m = self._migration()

        rewrite_compose_for_rename(data)
        m._normalize_services_networks(data)

        back = data["networks"]["backend-network"]
        assert "external" not in back
        assert back["name"] == "fm-backend-network"
        assert "ipam" not in back


def _migration(tmp_path):
    m = MigrationV100(output_handler=MagicMock())
    m.backup_manager = MagicMock()
    return m


def _bench(tmp_path, name="shop"):
    bench = MagicMock()
    bench.name = name
    bench.path = tmp_path / name
    (bench.path / "workspace" / "frappe-bench" / "sites").mkdir(parents=True)
    return bench


def _write_site_config(bench, site: str, config: dict):
    site_dir = bench.path / "workspace" / "frappe-bench" / "sites" / site
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "site_config.json").write_text(json.dumps(config))
    return site_dir / "site_config.json"


class TestDbHostRewrite:
    def test_the_shared_host_is_renamed_and_backed_up_first(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        config_path = _write_site_config(bench, "shop.localhost", {"db_host": "global-db", "db_name": "x"})

        assert m._rewrite_db_hosts(bench) is True

        rewritten = json.loads(config_path.read_text())
        assert rewritten["db_host"] == "mariadb"
        assert rewritten["db_name"] == "x"
        m.backup_manager.backup.assert_called_once_with(config_path, bench_name="shop")

    def test_an_external_endpoint_is_never_touched(self, tmp_path):
        """`db_host` naming anything but the shared service is someone else's server."""
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        config_path = _write_site_config(bench, "ext.example.com", {"db_host": "rds.internal", "db_name": "x"})

        assert m._rewrite_db_hosts(bench) is False

        assert json.loads(config_path.read_text())["db_host"] == "rds.internal"
        m.backup_manager.backup.assert_not_called()

    def test_the_legacy_common_fallback_is_renamed_too(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        common = bench.path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json"
        common.write_text(json.dumps({"db_host": "global-db", "db_port": 3306}))

        assert m._rewrite_db_hosts(bench) is True

        assert json.loads(common.read_text())["db_host"] == "mariadb"

    def test_invalid_json_is_reported_and_left_untouched(self, tmp_path):
        """A migration must not turn a broken config into a stack trace or an empty file."""
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        config_path = _write_site_config(bench, "shop.localhost", {})
        config_path.write_text("{not json")

        assert m._rewrite_db_hosts(bench) is False

        assert config_path.read_text() == "{not json"
        assert m.output.warning.called


class TestStaleBenchFixedBeforeTheFirstDatabaseQuery:
    """A bench whose services tier was already renamed before IT arrived -- restored from
    backup, added from another host, or migrated later via the bench gate -- still records
    `global-db` and the pre-rename compose networks. `bench_basic_backup` is the FIRST thing
    that reads either, to build the per-site database connection and, on a stopped bench, to
    start a throwaway container for it; `_service_rename_bench` only corrects them later, in
    `migrate_bench`. Measured live as case M2: "Service global-db db server : Failed to get
    list of all databases."
    """

    def test_db_host_and_compose_networks_are_already_renamed_when_the_base_backup_runs(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(
            "frappe_manager.site_manager.modules.bench_docker.get_proxy_ip_on_frontend", lambda: None
        )
        m = MigrationV100.__new__(MigrationV100)
        m.output = MagicMock()
        m.backup_manager = BackupManager(name="1.0.0", backup_dir=tmp_path / "backups")
        m._get_image_tag_for_migration = MagicMock(return_value="v1.0.0")

        bench = _bench(tmp_path, name="migdev.localhost")
        config_path = _write_site_config(bench, "migdev.localhost", {"db_host": "global-db", "db_name": "x"})
        (bench.path / "docker-compose.yml").write_text(BENCH_COMPOSE)

        seen: dict = {}

        def _capture_base_backup(self_, bench_arg):
            seen["db_host"] = json.loads(config_path.read_text())["db_host"]
            compose = _load((bench.path / "docker-compose.yml").read_text())
            seen["frappe_networks"] = list(compose["services"]["frappe"]["networks"])

        with patch.object(migrate_mod.MigrationBase, "bench_basic_backup", _capture_base_backup):
            m.bench_basic_backup(bench)

        assert seen["db_host"] == "mariadb"
        assert seen["frappe_networks"] == ["site-network", "backend-network", "frontend-network"]


def _docker_exception() -> DockerException:
    """A real DockerException, as raised by the docker compose wrapper when the daemon fails."""
    return DockerException(
        ["docker", "compose", "up"],
        SubprocessOutput(stdout=[], stderr=["Cannot connect to the Docker daemon"], combined=[], exit_code=1),
    )


class TestRollbackPath:
    """The undo code only ever runs during a real disaster, so it is rehearsed HERE.
    Both of these pin bugs that were found live on a failed cutover: the services compose
    was not restored (the framework's restore loop cannot be assumed to have run first),
    and a legacy install's externally-declared networks were never recreated, so the
    restored stack could not start."""

    def _rollback_migration(self, tmp_path, compose_text):
        m = MigrationV100(output_handler=MagicMock())
        m._was_running = set()
        m._old_subnets = {"frontend-network": "10.0.1.0/24", "backend-network": None}
        m.backup_manager = MagicMock()
        m.services_manager = MagicMock()
        m.benches_manager = MagicMock()
        m.benches_manager.get_all_benches.return_value = {}
        compose_path = tmp_path / "docker-compose.yml"
        compose_path.write_text(compose_text)
        m.services_manager.compose_file_manager.compose_path = compose_path
        # No stock images declared by default: tests that exercise an `up()` through
        # `_up_resolving_loaded_images` and care about image resolution override this.
        m.services_manager.compose_file_manager.get_all_images.return_value = {}
        return m, compose_path

    def test_the_services_compose_is_restored_explicitly_after_the_renamed_stack_is_torn_down(self, tmp_path):
        m, compose_path = self._rollback_migration(tmp_path, "services: {}\n")
        backup = MagicMock()
        backup.src = compose_path
        m.backup_manager.backups = [MagicMock(src=tmp_path / "other"), backup]

        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
        ):
            m._undo_service_rename_services()

        m.backup_manager.restore.assert_called_once_with(backup, force=True)
        # order: renamed stack down, THEN restore. Starting the stack back up is deliberately
        # NOT this function's job any more -- `undo_services_migrate` only does that last, via
        # `_start_restored_global_stack`, after the engine datadir rollback has had its turn.
        m.services_manager.compose.down.assert_called_once()
        m.services_manager.compose.up.assert_not_called()

    def test_a_stuck_bench_down_ahead_of_the_network_rollback_warns_the_operator(self, tmp_path, monkeypatch):
        """A bench that will not come down keeps its containers on the RENAMED network -- the
        exact state that strands the restored proxy on the other side of it. Logging it to a
        file nobody is tailing and reporting "Rollback complete." anyway is the bug; this pins
        that the operator sees it on screen instead."""
        m, compose_path = self._rollback_migration(tmp_path, "services: {}\n")
        m.backup_manager.backups = []
        bench_compose = tmp_path / "benches" / "shop.localhost" / "docker-compose.yml"
        m.benches_manager.get_all_benches.return_value = {"shop.localhost": bench_compose}

        class _StuckBench:
            def __init__(self, name, path, output=None):
                self.name = name
                self.path = path
                self.running = True
                self.compose = MagicMock()
                self.compose.down.side_effect = _docker_exception()

        monkeypatch.setattr(migrate_mod, "MigrationBench", _StuckBench)

        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
        ):
            m._undo_service_rename_services()

        warnings = " ".join(str(c.args[0]) for c in m.output.warning.call_args_list if c.args)
        assert "shop.localhost" in warnings
        # A stuck bench is not a reason to also leave the services compose untorn-down.
        m.services_manager.compose.down.assert_called_once()

    def test_a_stuck_renamed_stack_down_warns_the_operator(self, tmp_path):
        """Same shape one level up: the renamed services stack itself refusing to go down is
        the most direct way to end up with the 1.0.0 proxy still holding :80 while every
        restored bench lands on the old network -- a silent `logger.exception` is invisible to
        the operator reading "Rollback complete." on their screen."""
        m, compose_path = self._rollback_migration(tmp_path, "services: {}\n")
        m.backup_manager.backups = []
        m.services_manager.compose.down.side_effect = _docker_exception()

        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
        ):
            m._undo_service_rename_services()

        warnings = " ".join(str(c.args[0]) for c in m.output.warning.call_args_list if c.args)
        assert "renamed global stack" in warnings

    def test_the_restored_stack_is_started_last_and_benches_follow(self, tmp_path):
        """`_start_restored_global_stack` -- not `_undo_service_rename_services` -- is what
        brings the stack and the benches back, and it does so in that order, with the proxy
        reload last: it has to see whatever addresses the bench restart just produced."""
        m, compose_path = self._rollback_migration(tmp_path, "services: {}\n")
        m.backup_manager.backups = []
        benches_dir = tmp_path / "benches"
        bench_path = benches_dir / "shop.localhost"
        bench_path.mkdir(parents=True)
        (bench_path / "docker-compose.yml").write_text("services: {}\n")
        m.benches_dir = benches_dir
        m._was_running = {"shop.localhost"}
        m._start_bench = MagicMock()
        m._reload_proxy = MagicMock()
        order = []
        m.services_manager.compose.up.side_effect = lambda **_: order.append("stack-up")
        m._start_bench.side_effect = lambda *_: order.append("bench-start")
        m._reload_proxy.side_effect = lambda: order.append("proxy-reload")

        m._start_restored_global_stack()

        # `_up_resolving_loaded_images` always ups with pull="never": nothing was declared
        # present in this fixture's (empty) `get_all_images`, so there is nothing to resolve.
        m.services_manager.compose.up.assert_called_once_with(
            services=[], detach=True, pull="never", stream=False
        )
        m._start_bench.assert_called_once()
        m._reload_proxy.assert_called_once()
        assert order == ["stack-up", "bench-start", "proxy-reload"]

    def test_a_failed_proxy_reload_warns_but_does_not_fail_the_rollback(self, tmp_path):
        """The stack and the bench are already confirmed up by this point; a reload hiccup is
        worth flagging, not a reason to report the whole rollback as failed."""
        m, compose_path = self._rollback_migration(tmp_path, "services: {}\n")
        m.backup_manager.backups = []
        m._was_running = set()
        m._reload_proxy = MagicMock(side_effect=_docker_exception())

        m._start_restored_global_stack()

        m.output.warning.assert_called_once()
        m.output.display_error.assert_not_called()

    def test_a_failed_restart_stops_the_rollback_instead_of_warning(self, tmp_path):
        """A rollback that cannot bring the stack back up has not delivered a serving host,
        so this must be fatal (exit 1) rather than a warning the operator can miss, and must
        not go on to attempt benches against a stack that is known to be down."""
        m, compose_path = self._rollback_migration(tmp_path, "services: {}\n")
        m.backup_manager.backups = []
        m._was_running = {"shop.localhost"}
        m._start_bench = MagicMock()
        m.services_manager.compose.up.side_effect = _docker_exception()

        with pytest.raises(TerminalRollbackFailure):
            m._start_restored_global_stack()

        # Not yet displayed: the message rides the exception until the end of the whole unwind.
        m.output.display_error.assert_not_called()
        m.output.warning.assert_not_called()
        m._start_bench.assert_not_called()

    def test_a_legacy_externally_declared_network_is_recreated_with_the_captured_subnet(self, tmp_path):
        legacy = (
            "networks:\n"
            "  global-frontend-network:\n"
            "    name: fm-global-frontend-network\n"
            "    external: true\n"
        )
        m, compose_path = self._rollback_migration(tmp_path, legacy)
        m.backup_manager.backups = []

        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
        ) as run_cmd:
            m._undo_service_rename_services()

        created = [c.args[0] for c in run_cmd.call_args_list if c.args[0][:3] == ["docker", "network", "create"]]
        assert created == [
            ["docker", "network", "create", "--subnet", "10.0.1.0/24", "fm-global-frontend-network"]
        ]

    def test_a_compose_that_owns_its_networks_gets_no_manual_network_creation(self, tmp_path):
        """The server-shaped world: compose creates its own networks on up; creating them
        by hand first would leave unlabeled networks compose then refuses to adopt."""
        owned = "networks:\n  frontend-network:\n    name: fm-frontend-network\n"
        m, compose_path = self._rollback_migration(tmp_path, owned)
        m.backup_manager.backups = []

        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
        ) as run_cmd:
            m._undo_service_rename_services()

        assert not any(c.args[0][:3] == ["docker", "network", "create"] for c in run_cmd.call_args_list)


class TestBenchRestartReloadsTheProxyBeforeWaiting:
    """The explicit docker-gen kick used to run exactly once, at the very tail of
    `_start_restored_global_stack`, AFTER every bench had already spent its own 90-second
    `_wait_bench_answers` budget against a proxy nobody had told to re-render -- the deadline
    the e2e rollback drill reported as missed was spent entirely before the one reload that
    could have fixed it. Moving the kick INTO `_start_bench`, ahead of the wait, is what lets
    the wait observe a route that actually exists."""

    def _bench(self, tmp_path, name="shop.localhost"):
        (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        return SimpleNamespace(name=name, path=tmp_path)

    def test_the_proxy_is_reloaded_before_the_bench_is_asked_to_answer(self, tmp_path, monkeypatch):
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(migrate_mod, "DockerClient", lambda compose_file_path, output=None: MagicMock())
        order = []
        m._reload_proxy = MagicMock(side_effect=lambda: order.append("proxy-reload"))
        m._wait_bench_answers = MagicMock(side_effect=lambda *_: order.append("wait-answers"))

        m._start_bench(self._bench(tmp_path))

        assert order == ["proxy-reload", "wait-answers"]

    def test_a_failed_reload_still_lets_the_wait_run(self, tmp_path, monkeypatch):
        """A reload hiccup is worth a warning, not a reason to skip finding out whether the
        bench answers anyway."""
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(migrate_mod, "DockerClient", lambda compose_file_path, output=None: MagicMock())
        m._reload_proxy = MagicMock(side_effect=_docker_exception())
        m._wait_bench_answers = MagicMock()

        m._start_bench(self._bench(tmp_path))

        m._wait_bench_answers.assert_called_once()
        m.output.warning.assert_called_once()

    def test_the_admin_tools_pull_carries_a_bound_even_though_its_failure_is_suppressed(self, tmp_path, monkeypatch):
        """The failure is suppressed as best-effort -- a stale registry must not stop a
        rollback's bench restart -- but a HANG is not a failure, and the suppress was never
        going to see one: it only catches an exception, and nothing before this bounded the
        subprocess call itself."""
        (tmp_path / "docker-compose.admin-tools.yml").write_text("services: {}\n")
        admin_tools_client = MagicMock()
        admin_tools_client.compose.get_all_services_status.return_value = [{"Service": "adminer", "State": "running"}]
        admin_tools_client.compose.declared_services.return_value = ["adminer"]
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(
            migrate_mod,
            "DockerClient",
            lambda compose_file_path, output=None: (
                admin_tools_client if compose_file_path.name == "docker-compose.admin-tools.yml" else MagicMock()
            ),
        )
        m._reload_proxy = MagicMock()
        m._wait_bench_answers = MagicMock()

        m._start_bench(self._bench(tmp_path))

        admin_tools_client.compose.pull.assert_called_once_with(
            stream=False, exec_timeout=migrate_mod.ADMIN_TOOLS_PULL_EXEC_TIMEOUT_SECONDS
        )

    def test_a_stopped_admin_tools_project_is_not_started(self, tmp_path, monkeypatch):
        """`compose up(services=[])` starts every service in the file -- an operator who
        switched admin tools off before this rename must not find them running after it."""
        (tmp_path / "docker-compose.admin-tools.yml").write_text("services: {}\n")
        admin_tools_client = MagicMock()
        admin_tools_client.compose.get_all_services_status.return_value = []
        admin_tools_client.compose.declared_services.return_value = ["adminer"]
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(
            migrate_mod,
            "DockerClient",
            lambda compose_file_path, output=None: (
                admin_tools_client if compose_file_path.name == "docker-compose.admin-tools.yml" else MagicMock()
            ),
        )
        m._reload_proxy = MagicMock()
        m._wait_bench_answers = MagicMock()

        m._start_bench(self._bench(tmp_path))

        admin_tools_client.compose.pull.assert_not_called()
        admin_tools_client.compose.up.assert_not_called()


class TestBenchUpButSlowIsNotReportedAsUnrestorable:
    """A bench whose containers came back and whose proxy route was reloaded, but that has not
    finished booting by the time `_wait_bench_answers` gives up, is a materially different claim
    than a bench that never came back at all -- the e2e rollback drill (M10) escalated the first
    into the second: `fmx migrate` reported "could not be restored" on a bench the very next
    `fmx start` showed ten containers up and answering on."""

    def _bench(self, tmp_path, name="migprod.localhost"):
        (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        return SimpleNamespace(name=name, path=tmp_path)

    def test_a_bench_up_but_slow_counts_as_reverted_not_incomplete(self, tmp_path, monkeypatch):
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(migrate_mod, "DockerClient", lambda compose_file_path, output=None: MagicMock())
        m._reload_proxy = MagicMock()
        m._wait_bench_answers = MagicMock(return_value=False)

        result = m._start_bench(self._bench(tmp_path))

        assert result is True
        assert not any("could not be restored" in str(e) for e in m.rollback_incomplete)
        assert not any(e == "migprod.localhost (not answering)" for e in m.rollback_incomplete)
        assert any("migprod.localhost" in e and "up" in e for e in m.rollback_reverted)

    def test_a_bench_that_never_comes_back_up_is_still_incomplete(self, tmp_path, monkeypatch):
        """The actually-worse failure (containers never started) must keep its own, stronger
        claim -- this fix narrows "not answering yet" without blunting a real non-start."""
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(migrate_mod, "DockerClient", lambda compose_file_path, output=None: MagicMock())
        m.services_manager = MagicMock()

        def _raise_up(*_a, **_k):
            raise _docker_exception()

        bench = self._bench(tmp_path)
        client = MagicMock()
        client.compose.up.side_effect = _raise_up
        monkeypatch.setattr(migrate_mod, "DockerClient", lambda compose_file_path, output=None: client)

        result = m._start_bench(bench)

        assert result is False
        assert "migprod.localhost (did not come back up)" in m.rollback_incomplete

    def test_an_admin_tools_up_failure_does_not_fail_the_whole_bench(self, tmp_path, monkeypatch):
        """The exact false failure the e2e rollback drill reported (M3): migprod's main and
        worker containers had already come up when only admin-tools' `up` failed, but one
        `except DockerException` wrapped around EVERY file's `up` turned that into
        "migprod.localhost (did not come back up)" for the whole bench."""
        (tmp_path / "docker-compose.admin-tools.yml").write_text("services: {}\n")
        admin_tools_client = MagicMock()
        admin_tools_client.compose.get_all_services_status.return_value = [{"Service": "adminer", "State": "running"}]
        admin_tools_client.compose.declared_services.return_value = ["adminer"]
        admin_tools_client.compose.up.side_effect = _docker_exception()
        main_client = MagicMock()
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(
            migrate_mod,
            "DockerClient",
            lambda compose_file_path, output=None: (
                admin_tools_client if compose_file_path.name == "docker-compose.admin-tools.yml" else main_client
            ),
        )
        m._reload_proxy = MagicMock()
        m._wait_bench_answers = MagicMock(return_value=True)

        result = m._start_bench(self._bench(tmp_path))

        assert result is True
        main_client.compose.up.assert_called_once_with(services=[], detach=True, pull="never", stream=False)
        assert not any("did not come back up" in e and "admin tools" not in e for e in m.rollback_incomplete)
        assert any("admin tools" in e for e in m.rollback_incomplete)

    def test_the_wait_warning_does_not_repeat_the_bench_name(self, tmp_path, monkeypatch):
        """`domain` is the bench's own name for the common single-site case; the old wording
        named it twice in one clause ("X is up but X did not answer"). Naming it once more in
        the actionable `fmx info` hint at the end is a different, legitimate purpose."""
        m = MigrationV100(output_handler=MagicMock())
        monkeypatch.setattr(
            "frappe_manager.site_manager.modules.bench_docker.get_proxy_ip_on_frontend", lambda: None
        )

        m._wait_bench_answers(self._bench(tmp_path), deadline_seconds=0)

        message = m.output.warning.call_args.args[0]
        assert "is up but migprod.localhost did not answer" not in message
        assert message.count("migprod.localhost") == 2  # the subject, and the `fmx info` hint


class _StopHereError(Exception):
    """Raised from a mock to prove execution reached that call, without running the
    (heavily docker-dependent) code past it."""


class TestBenchTierImagePreflight:
    """`_service_rename_services` must refuse BEFORE step 1 ('Taking every bench down') if
    the images its own retag is about to name are not pullable -- a host that takes every
    bench down first and discovers an unpublished tag second is left serving nothing."""

    def _migration(self):
        m = MigrationV100(output_handler=MagicMock())
        m.is_dev_environment = False
        m.effective_image_tag = "v1.0.0"
        m.backup_manager = MagicMock()
        m.services_manager = MagicMock()
        m.services_manager.compose_file_manager.exists.return_value = True
        # Old service names: NOT yet renamed, so the dev-rerun short-circuit is not taken and
        # the preflight actually runs.
        m.services_manager.compose_file_manager.yml = {
            "services": {"global-db": {}, "global-nginx-proxy": {}}
        }
        m.benches_manager = MagicMock()
        return m

    def test_an_unpullable_image_aborts_before_any_bench_is_enumerated(self, monkeypatch):
        monkeypatch.delenv("FMX_DOCKER_IMAGE_TAG", raising=False)
        m = self._migration()
        manifest_error = DockerException(
            ["docker", "manifest", "inspect", "x"],
            SubprocessOutput([], ["manifest unknown"], ["manifest unknown"], 1),
        )

        with (
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code",
                side_effect=manifest_error,
            ),
            pytest.raises(MigrationExceptionInBench),
        ):
            m._service_rename_services()

        # Nothing taken down. Not "benches were never enumerated": the preflight READS each
        # bench's compose to learn the third-party images it pins, which touches nothing.
        # `_rename_started` is the flag that actually says this host is owed a teardown.
        assert getattr(m, "_rename_started", False) is False
        lines = [c.args[0] for c in m.output.display_error.call_args_list]
        # "No bench was touched", not "Nothing was changed": on a host below 0.20.0 the earlier
        # migration in the chain has already applied and stamped the ledger, and an operator
        # reads that version when deciding whether a rollback is safe.
        assert lines == [
            "⛔ The fmx 1.0.0 images are not available "
            "(ghcr.io/rtcamp/frappe-manager-frappe:v1.0.0: manifest unknown). "
            "No bench was touched by the 1.0.0 upgrade and every bench is still running"
        ]
        continuation = [c.args[0] for c in m.output.print.call_args_list]
        assert any("Try again once they are published" in line for line in continuation)

    def test_pullable_images_proceed_past_the_preflight(self, monkeypatch):
        monkeypatch.delenv("FMX_DOCKER_IMAGE_TAG", raising=False)
        m = self._migration()
        m.benches_manager.get_all_benches.side_effect = _StopHereError()

        with (
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
            ),
            pytest.raises(_StopHereError),
        ):
            m._service_rename_services()

        m.benches_manager.get_all_benches.assert_called_once()
        m.output.display_error.assert_not_called()


class TestNamedVolumeCopyIsNotMacOnly:
    """`_copy_data_volume` used to run only `if platform.system() == "Darwin"`, on the
    assumption that a named-volume datadir only ever happens on macOS. A legacy install
    (0.19.0/0.20.0 predate fm's bind-mount default) can carry one on Linux too, and skipping
    the copy there left the renamed compose pointing at a brand-new EMPTY volume -- which an
    unprivileged mariadb entrypoint cannot even initialize (`Errcode: 13 "Permission
    denied"` on `./ddl_recovery.log`), so the renamed container crash-loops forever. Measured
    live on a Linux host: `docker logs` on the crash-looping container showed exactly that
    permission error on a freshly auto-created, empty, root-owned volume."""

    def _migration(self):
        m = MigrationV100(output_handler=MagicMock())
        m.is_dev_environment = False
        m.effective_image_tag = "v1.0.0"
        m.backup_manager = MagicMock()
        m.services_manager = MagicMock()
        m.services_manager.compose_file_manager.exists.return_value = True
        m.services_manager.compose_file_manager.yml = {
            "services": {"global-db": {}, "global-nginx-proxy": {}}
        }
        m.benches_manager = MagicMock()
        m.benches_manager.get_all_benches.return_value = {}
        return m

    def test_the_copy_runs_on_linux_once_the_stack_is_down(self, monkeypatch):
        monkeypatch.delenv("FMX_DOCKER_IMAGE_TAG", raising=False)
        m = self._migration()
        m._copy_data_volume = MagicMock(side_effect=_StopHereError())

        with (
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
            ),
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.platform.system",
                return_value="Linux",
            ),
            pytest.raises(_StopHereError),
        ):
            m._service_rename_services()

        # Reached AFTER both stacks came down, not skipped for being on the "wrong" OS.
        m._copy_data_volume.assert_called_once_with()
        m.services_manager.compose.down.assert_called_once()

    def test_the_copy_also_runs_on_darwin(self, monkeypatch):
        """Same call, same place -- the fix removes a platform branch, it does not add one
        the other way around."""
        monkeypatch.delenv("FMX_DOCKER_IMAGE_TAG", raising=False)
        m = self._migration()
        m._copy_data_volume = MagicMock(side_effect=_StopHereError())

        with (
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code"
            ),
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.platform.system",
                return_value="Darwin",
            ),
            pytest.raises(_StopHereError),
        ):
            m._service_rename_services()

        m._copy_data_volume.assert_called_once_with()


class TestCopyDataVolumePrimitive:
    """`_copy_data_volume` itself carries no OS branch (the bug was the CALLER gating it);
    these pin that it behaves identically regardless of what `platform.system()` reports."""

    def _migration(self):
        m = MigrationV100(output_handler=MagicMock())
        m.services_manager = MagicMock()
        return m

    @pytest.mark.parametrize("system", ["Linux", "Darwin"])
    def test_copies_the_real_daemon_volume_regardless_of_platform(self, system):
        m = self._migration()

        def volume_exists(name):
            return name == "services_fm-global-db-data"

        with (
            patch.object(MigrationV100, "_volume_exists", side_effect=volume_exists),
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.platform.system",
                return_value=system,
            ),
        ):
            m._copy_data_volume()

        m.services_manager.docker.run.assert_called_once()
        kwargs = m.services_manager.docker.run.call_args.kwargs
        assert kwargs["volume"] == [
            "services_fm-global-db-data:/from:ro",
            f"{migrate_mod.NEW_VOLUME_NAME}:/to",
        ]

    @pytest.mark.parametrize("system", ["Linux", "Darwin"])
    def test_no_op_when_the_datadir_is_a_bind_mount(self, system):
        """Neither `OLD_VOLUME_CANDIDATES` name exists -- the ordinary bind-mount shape --
        so there is nothing to copy, on either OS."""
        m = self._migration()

        with (
            patch.object(MigrationV100, "_volume_exists", return_value=False),
            patch(
                "frappe_manager.migration_manager.migrations.migrate_1_0_0.platform.system",
                return_value=system,
            ),
        ):
            m._copy_data_volume()

        m.services_manager.docker.run.assert_not_called()

    def test_the_old_volume_is_not_called_a_rollback_path(self):
        """The engine upgrade already ran in place on this volume before this copy runs (see
        `migrate_services`'s ordering comment), so by the time this prints, the old volume
        holds the SAME upgraded data as the new one -- not pre-upgrade data. Calling it "kept
        as the rollback path" told an operator keeping it for that reason to keep the wrong
        artifact; the message must name the REAL pre-upgrade backup instead."""
        m = self._migration()
        m._engine_rollback_state = migrate_mod._EngineUpgradeRollbackState(
            datadir=None,
            datadir_backup=None,
            volume="services_fm-global-db-data",
            volume_backup={"tier": "copy", "volume": "services_fm-global-db-data-pre-upgrade-20260101", "total_bytes": 0},
        )

        with patch.object(MigrationV100, "_volume_exists", side_effect=lambda name: name == "services_fm-global-db-data"):
            m._copy_data_volume()

        printed = " ".join(str(c.args[0]) for c in m.output.effect.call_args_list if c.args)
        assert "rollback path" not in printed
        assert "safe to remove" in printed
        assert "services_fm-global-db-data-pre-upgrade-20260101" in printed

    def test_no_pre_upgrade_backup_this_run_is_said_plainly(self):
        """`--skip-db-backup` (or a prior run that already upgraded the engine) leaves no
        `_engine_rollback_state` to name a real backup from. The message must say so, not
        silently fall back to calling the old volume a rollback path again."""
        m = self._migration()
        # No `_engine_rollback_state` set at all -- the plain `--skip-db-backup` shape.

        with patch.object(MigrationV100, "_volume_exists", side_effect=lambda name: name == "services_fm-global-db-data"):
            m._copy_data_volume()

        printed = " ".join(str(c.args[0]) for c in m.output.effect.call_args_list if c.args)
        assert "rollback path" not in printed
        assert "No pre-upgrade backup was taken this run" in printed


def _write_bench_config(bench, text: str):
    bench.path.mkdir(parents=True, exist_ok=True)
    path = bench.path / "bench_config.toml"
    path.write_text(text)
    return path


class TestTelemetryTableRewrite:
    """`[monitoring.newrelic]` and the v0.19.0 flat keys both become `[telemetry.newrelic]`.

    The flat hop is the one that matters: v0.19.0 wrote `newrelic_enabled` /
    `newrelic_license_key` at the top level, the 1.0.0 development line moved to a table and stopped
    reading them, and NO migration carried them over. `BenchConfig` is `extra="allow"`, so the
    keys neither raised nor were read and every bench reporting to NewRelic silently stopped on
    upgrade. Both hops are pinned here because both still exist on real disks.
    """

    def test_the_flat_v0_19_keys_are_carried_into_the_table(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(
            bench, 'name = "shop"\nnewrelic_enabled = true\nnewrelic_license_key = "eu01xx"\n'
        )

        assert m._rewrite_telemetry_table(bench) is True

        doc = tomlkit.parse(path.read_text())
        assert doc["telemetry"]["newrelic"]["enabled"] is True
        assert doc["telemetry"]["newrelic"]["license_key"] == "eu01xx"

    def test_the_flat_keys_are_deleted_not_left_beside_the_table(self, tmp_path):
        """Writers merge and never strip, so a leftover key would outlive every later write."""
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(
            bench, 'name = "shop"\nnewrelic_enabled = true\nnewrelic_license_key = "eu01xx"\n'
        )

        m._rewrite_telemetry_table(bench)

        text = path.read_text()
        assert "newrelic_enabled" not in text
        assert "newrelic_license_key" not in text

    def test_the_monitoring_table_is_renamed_and_removed(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(
            bench, 'name = "shop"\n\n[monitoring.newrelic]\nenabled = true\nlicense_key = "eu01xx"\n'
        )

        assert m._rewrite_telemetry_table(bench) is True

        doc = tomlkit.parse(path.read_text())
        assert "monitoring" not in doc
        assert doc["telemetry"]["newrelic"]["license_key"] == "eu01xx"

    def test_an_unknown_provider_sub_table_moves_too(self, tmp_path):
        """`[monitoring]` was extra="allow", so a hand-written sibling is a real possibility and
        must not be dropped on the floor by a newrelic-only rewrite."""
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(bench, 'name = "shop"\n\n[monitoring.datadog]\nenabled = true\n')

        m._rewrite_telemetry_table(bench)

        doc = tomlkit.parse(path.read_text())
        assert doc["telemetry"]["datadog"]["enabled"] is True

    def test_a_disabled_flat_config_still_moves_with_its_key(self, tmp_path):
        """Off with a stored key must stay off with a stored key: `fm telemetry enable` reuses it."""
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(
            bench, 'name = "shop"\nnewrelic_enabled = false\nnewrelic_license_key = "eu01xx"\n'
        )

        m._rewrite_telemetry_table(bench)

        doc = tomlkit.parse(path.read_text())
        assert doc["telemetry"]["newrelic"]["enabled"] is False
        assert doc["telemetry"]["newrelic"]["license_key"] == "eu01xx"

    def test_a_bench_with_neither_shape_is_left_untouched(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(bench, 'name = "shop"\n')

        assert m._rewrite_telemetry_table(bench) is False
        assert path.read_text() == 'name = "shop"\n'
        m.backup_manager.backup.assert_not_called()

    def test_it_is_idempotent_because_dev_builds_re_run_migrations(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(
            bench, 'name = "shop"\nnewrelic_enabled = true\nnewrelic_license_key = "eu01xx"\n'
        )

        m._rewrite_telemetry_table(bench)
        first = path.read_text()
        assert m._rewrite_telemetry_table(bench) is False
        assert path.read_text() == first

    def test_an_already_migrated_table_wins_over_a_stale_legacy_one(self, tmp_path):
        """A half-migrated bench must not have its current value overwritten by the old table."""
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(
            bench,
            'name = "shop"\n\n[telemetry.newrelic]\nenabled = true\nlicense_key = "new"\n'
            '\n[monitoring.newrelic]\nenabled = false\nlicense_key = "old"\n',
        )

        m._rewrite_telemetry_table(bench)

        doc = tomlkit.parse(path.read_text())
        assert doc["telemetry"]["newrelic"]["license_key"] == "new"
        assert "monitoring" not in doc

    def test_the_file_is_backed_up_before_being_rewritten(self, tmp_path):
        m = _migration(tmp_path)
        bench = _bench(tmp_path)
        path = _write_bench_config(bench, 'name = "shop"\nnewrelic_enabled = true\n')

        m._rewrite_telemetry_table(bench)

        m.backup_manager.backup.assert_called_once_with(path, bench_name="shop")


class TestProxyIpPin:
    """A migrated proxy that comes back on a different address strands every bench: their
    extra_hosts still name the old one, so server-side self-calls die while public traffic
    keeps answering 200. Measured: the proxy moved 10.1.0.2 -> 10.1.0.9 and the call failed."""

    def _compose(self, networks):
        return {"services": {"nginx-proxy": {"container_name": "fm_nginx-proxy", "networks": networks}}}

    def test_the_address_the_proxy_already_holds_is_written_onto_its_service(self):
        migration = MigrationV100.__new__(MigrationV100)
        migration._old_proxy_ip = "10.1.0.2"
        data = self._compose({"frontend-network": None})

        migration._pin_proxy_ip(data)

        entry = data["services"]["nginx-proxy"]["networks"]["frontend-network"]
        assert entry["ipv4_address"] == "10.1.0.2"

    def test_the_legacy_list_form_is_converted_so_it_can_carry_an_address(self):
        migration = MigrationV100.__new__(MigrationV100)
        migration._old_proxy_ip = "10.1.0.2"
        data = self._compose(["frontend-network", "backend-network"])

        migration._pin_proxy_ip(data)

        networks = data["services"]["nginx-proxy"]["networks"]
        assert networks["frontend-network"]["ipv4_address"] == "10.1.0.2"
        assert "backend-network" in networks

    def test_an_address_the_operator_already_pinned_is_never_overwritten(self):
        migration = MigrationV100.__new__(MigrationV100)
        migration._old_proxy_ip = "10.1.0.2"
        data = self._compose({"frontend-network": {"ipv4_address": "10.1.0.50"}})

        migration._pin_proxy_ip(data)

        assert data["services"]["nginx-proxy"]["networks"]["frontend-network"]["ipv4_address"] == "10.1.0.50"

    def test_nothing_is_written_when_the_proxy_was_not_running(self):
        migration = MigrationV100.__new__(MigrationV100)
        migration._old_proxy_ip = None
        data = self._compose({"frontend-network": None})

        migration._pin_proxy_ip(data)

        assert data["services"]["nginx-proxy"]["networks"]["frontend-network"] is None


class TestThePostgresServiceIsUsable:
    """The service 1.0.0 adds is switched off, so nothing starts it for weeks -- which is why a
    template placeholder left in it surfaced only when an operator finally turned postgres on,
    with docker refusing the literal braces as an invalid reference.
    """

    def test_the_added_service_names_a_real_image_not_the_template_placeholder(self, tmp_path, monkeypatch):
        from frappe_manager.migration_manager.migrations import migrate_1_0_0 as mod

        services_dir = tmp_path / "services"
        services_dir.mkdir()
        (services_dir / "docker-compose.yml").write_text("services:\n  mariadb: {}\n")
        monkeypatch.setattr(mod, "CLI_SERVICES_DIRECTORY", services_dir, raising=False)
        monkeypatch.setattr("frappe_manager.CLI_SERVICES_DIRECTORY", services_dir, raising=False)

        migration = mod.MigrationV100.__new__(mod.MigrationV100)
        migration.output = MagicMock()
        migration.logger = MagicMock()
        migration._add_postgres_service()

        written = (services_dir / "docker-compose.yml").read_text()
        assert "{{" not in written, "a template placeholder reached the services compose"
        assert "postgres:" in written


class TestThePreflightSeesEachBenchsOwnImages:
    """A bench pins images fmx's templates never name, and they decide whether it can start.

    Measured on a production 0.19.0 clone twice. First the preflight checked only fmx's own
    frappe/nginx pair, so four benches migrated and then refused to start on an absent
    redis:6.2-alpine. Then the widened version joined "docker-compose.yml" onto a path that was
    ALREADY the compose file, so every bench was skipped in silence: a deliberately unreachable
    tag never appeared in the log and the migration completed. Silence is why this is pinned by
    the images collected rather than by a message.
    """

    def _bench_compose(self, tmp_path, image: str):
        bench = tmp_path / "qa1.localhost"
        bench.mkdir()
        compose = bench / "docker-compose.yml"
        compose.write_text(f"services:\n  redis-cache:\n    image: {image}\n")
        return compose

    def test_a_benchs_own_pin_is_checked(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FMX_DOCKER_IMAGE_TAG", raising=False)
        compose = self._bench_compose(tmp_path, "redis:6.2-alpine")
        m = MigrationV100(output_handler=MagicMock())
        m.is_dev_environment = False
        m.effective_image_tag = "v1.0.0"
        m.logger = MagicMock()
        m.services_manager = MagicMock()
        m.services_manager.docker.image_exists.return_value = True
        m.benches_manager = MagicMock()
        m.benches_manager.get_all_benches.return_value = {"qa1.localhost": compose}

        inspected = []
        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code",
            side_effect=lambda cmd, **kw: inspected.append(cmd[-1]),
        ):
            m._check_bench_tier_images_pullable()

        assert "redis:6.2-alpine" in inspected, (
            "the bench's own pin decides whether it can start, and skipping it is what let a host "
            "migrate into benches that could not run"
        )

    def test_a_missing_image_is_fetched_rather_than_left_for_the_first_start(self, tmp_path, monkeypatch):
        monkeypatch.delenv("FMX_DOCKER_IMAGE_TAG", raising=False)
        compose = self._bench_compose(tmp_path, "redis:6.2-alpine")
        m = MigrationV100(output_handler=MagicMock())
        m.is_dev_environment = False
        m.effective_image_tag = "v1.0.0"
        m.logger = MagicMock()
        m.services_manager = MagicMock()
        m.services_manager.docker.image_exists.side_effect = lambda ref: ref != "redis:6.2-alpine"
        m.benches_manager = MagicMock()
        m.benches_manager.get_all_benches.return_value = {"qa1.localhost": compose}

        with patch(
            "frappe_manager.migration_manager.migrations.migrate_1_0_0.run_command_with_exit_code",
            return_value=None,
        ):
            m._check_bench_tier_images_pullable()

        pulled = [c.args[0] for c in m.services_manager.docker.pull.call_args_list]
        assert pulled == ["redis:6.2-alpine"]
