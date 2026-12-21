"""`fm services info --json` structured payload (`build_services_info_data`).

Same defect class as `fm info`: the card's rich `Group` used to leak a memory address through
`json.dumps(default=str)`. Defended here: the payload carries plain facts (raw service state,
int byte sizes, real-ip ranges/header instead of the rendered sentence), the root db credentials
are nested by engine name (not a flat `root_db`, so a second engine is a new key, not a rename),
and a handler that does not ask for structured data still gets the rendered card untouched.
"""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import typer

from frappe_manager.commands.services.info import build_services_info_data
from frappe_manager.commands.services.info import info as services_info
from frappe_manager.site_manager.modules.realip import PROXY_CONF_FILENAME, build_proxy_realip_conf


class _CardSpy:
    """Stand-in for railcard.Card: enough surface for `info()` to run without touching Rich."""

    last: "_CardSpy | None" = None

    def __init__(self, *a, **k):
        self.facts: list[tuple[str, str]] = []
        _CardSpy.last = self

    def section(self, *a, **k):
        return self

    def fact(self, key, text=""):
        self.facts.append((key, text))
        return self

    def render(self):
        return "<rendered services>"


class _FakeHandler:
    """Records the payload `info()` hands to `print_data`, without a real OutputHandler."""

    def __init__(self, wants_structured_data: bool):
        self.wants_structured_data = wants_structured_data
        self.printed = None

    def change_head(self, *a, **k):
        pass

    def start(self, *a, **k):
        pass

    def stop(self, *a, **k):
        pass

    def print_data(self, payload):
        self.printed = payload


class ServicesInfoHarness:
    def __init__(self, tmp_path: Path, *, statuses=None, all_services=None, benches_dir: Path | None = None):
        self.confd = tmp_path / "confd"
        self.confd.mkdir(parents=True)
        # Unset by default: `discover_benches` finds nothing here, so `count_benches` returns
        # early and never touches `docker_client.container_states` -- the tests above this one
        # never need to know the bench-counting machinery exists.
        self.benches_dir = benches_dir if benches_dir is not None else tmp_path / "sites"

        self.services = MagicMock(name="services_manager")
        self.services.path = tmp_path / "services"
        self.services.database_manager.database_server_info = SimpleNamespace(
            user="root", password="rootpass", host="mariadb", port=3306
        )
        self.services.proxy_storage.dirs.confd.host = str(self.confd)
        declared = ["mariadb", "nginx-proxy"]
        self.services.compose_file_manager.get_services_list.side_effect = (
            lambda exclude_disabled=False: declared if not exclude_disabled else (all_services or declared)
        )
        self.services.compose_file_manager.get_container_names.return_value = {
            "mariadb": "fm__mariadb",
            "nginx-proxy": "fm__nginx-proxy",
        }
        default = [
            {"Service": "mariadb", "State": "running", "Name": "fm__mariadb"},
            {"Service": "nginx-proxy", "State": "running", "Name": "fm__nginx-proxy"},
        ]
        self.services.docker_client.compose.get_all_services_status.return_value = (
            default if statuses is None else statuses
        )
        # Every test below this one is about something else; a mismatch is the exception each
        # proxy-gid test below opts into explicitly, not something a bare MagicMock should
        # invent (unpacking it as (baked, host) would crash `info()` outright).
        self.services.proxy_docker_gid_mismatch.return_value = None

        from frappe_manager.metadata_manager import FMPruneConfig

        self.fm_config = MagicMock(name="fm_config_manager")
        self.fm_config.prune = FMPruneConfig()

        self.ctx = MagicMock(spec=typer.Context)
        self.ctx.obj = {"services": self.services, "fm_config_manager": self.fm_config}

    def run(self, monkeypatch, *, wants_structured_data: bool) -> _FakeHandler:
        from frappe_manager.output_manager import railcard

        monkeypatch.setattr(railcard, "Card", _CardSpy)
        monkeypatch.setattr(
            "frappe_manager.commands.services.info.CLI_BENCHES_DIRECTORY", self.benches_dir
        )
        handler = _FakeHandler(wants_structured_data)
        monkeypatch.setattr(
            "frappe_manager.commands.services.info.get_global_output_handler", lambda: handler
        )
        services_info(self.ctx)
        return handler


def test_json_payload_nests_the_root_db_credentials_by_engine(tmp_path, monkeypatch):
    """Nested under `database_servers.mariadb`, not a flat `root_db`: a second engine (postgres)
    is then a new key, never a breaking rename of this one."""
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["database_servers"] == {
        "mariadb": {"user": "root", "password": "rootpass", "host": "mariadb", "port": 3306}
    }


def test_json_payload_service_states_are_the_raw_strings(tmp_path, monkeypatch):
    """The card renders a status dot; the payload carries the bare docker state string."""
    handler = ServicesInfoHarness(
        tmp_path, statuses=[{"Service": "mariadb", "State": "running", "Name": "fm__mariadb"}]
    ).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["services"] == {"mariadb": "running", "nginx-proxy": "stopped"}
    assert handler.printed["status"] == "inactive"


def test_json_payload_trusted_proxies_carries_raw_ranges_and_header_not_a_sentence(tmp_path, monkeypatch):
    h = ServicesInfoHarness(tmp_path)
    (h.confd / PROXY_CONF_FILENAME).write_text(
        build_proxy_realip_conf(["203.0.113.0/24", "2400:cb00::/32"], "CF-Connecting-IP", recursive=True)
    )

    handler = h.run(monkeypatch, wants_structured_data=True)

    assert handler.printed["proxy"]["trusted_proxies"] == {
        "configured": True,
        "ranges": ["203.0.113.0/24", "2400:cb00::/32"],
        "header": "CF-Connecting-IP",
        "recursive": True,
    }


def test_json_payload_trusted_proxies_reports_not_configured_for_a_foreign_conf(tmp_path, monkeypatch):
    """A hand-written file with no fm marker must read as unconfigured, never described as fm's."""
    h = ServicesInfoHarness(tmp_path)
    (h.confd / PROXY_CONF_FILENAME).write_text("set_real_ip_from 10.0.0.0/8;\n")

    handler = h.run(monkeypatch, wants_structured_data=True)

    assert handler.printed["proxy"]["trusted_proxies"] == {
        "configured": False,
        "ranges": [],
        "header": None,
        "recursive": False,
    }


def test_json_payload_carries_the_published_ports(tmp_path, monkeypatch):
    """A consumer automating a fleet needs to know where fm answers; the card's rendered row is
    not parseable for that."""
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["proxy"]["ports"] == {"http": 80, "https": 443, "bind": None}


def test_json_payload_disk_sizes_are_ints(tmp_path, monkeypatch):
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    disk = handler.printed["disk"]
    assert isinstance(disk["stale_backup_bytes"], int)
    assert isinstance(disk["log_rotate_threshold_bytes"], int)
    assert isinstance(disk["actionable"], bool)


def test_json_payload_has_no_rich_object_or_path_values(tmp_path, monkeypatch):
    import json

    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    dumped = json.dumps(handler.printed)
    assert "object at 0x" not in dumped


def test_a_handler_that_does_not_want_structured_data_gets_the_card_itself(tmp_path, monkeypatch):
    """The human path takes the card, not a rendering of it: a drawing has no fields for the
    file sink to mask."""
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=False)

    assert handler.printed != "<rendered services>"
    assert hasattr(handler.printed, "fact")


def test_build_services_info_data_never_hardcodes_a_single_engine_key_name(tmp_path):
    """`database_servers` is a dict keyed by engine, not a flat `root_db`/`database_server`:
    postgres absent from `statuses` (its `disabled` compose profile still on) means absent here
    too, rather than reported with stale or made-up credentials."""
    services = MagicMock()
    services.path = tmp_path
    services.database_manager.database_server_info = SimpleNamespace(
        user="root", password="pw", host="mariadb", port=3306
    )
    services.proxy_storage.dirs.confd.host = str(tmp_path)

    from frappe_manager.metadata_manager import FMPruneConfig

    data = build_services_info_data(
        services, {"mariadb": "running"}, [], True, FMPruneConfig(), {"total": 0, "running": 0}, {}, None
    )

    assert set(data["database_servers"]) == {"mariadb"}
    services.database_server_info_for.assert_not_called()


def test_json_payload_adds_postgres_when_the_profile_is_active(tmp_path, monkeypatch):
    """Postgres is fm's second engine: once some site switches its `disabled` compose profile
    off, `statuses` carries it (`info()`'s own `exclude_disabled=True` read) and its root
    credentials belong under their own `database_servers.postgres` key."""
    h = ServicesInfoHarness(tmp_path, all_services=["mariadb", "nginx-proxy", "postgres"])
    h.services.database_server_info_for.return_value = SimpleNamespace(
        user="postgres", password="pgpass", host="postgres", port=5432
    )

    handler = h.run(monkeypatch, wants_structured_data=True)

    assert handler.printed["database_servers"]["postgres"] == {
        "user": "postgres",
        "password": "pgpass",
        "host": "postgres",
        "port": 5432,
    }



def test_json_payload_carries_fmx_version_and_host_paths(tmp_path, monkeypatch):
    """The first call of a session: an agent asking what host it is on must not need a second
    `fmx list` round trip for the version, or a third for where fm's own log lives."""
    from frappe_manager import CLI_DIR, CLI_LOG_DIRECTORY
    from frappe_manager.utils.helpers import get_current_fm_version

    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["fmx"] == get_current_fm_version()
    assert handler.printed["home"] == str(CLI_DIR)
    assert handler.printed["log"] == str(CLI_LOG_DIRECTORY / "fm.log")


def test_json_payload_benches_defaults_to_zero_when_none_exist(tmp_path, monkeypatch):
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["benches"] == {"total": 0, "running": 0}


def test_json_payload_benches_total_counts_a_bench_whose_config_will_not_load(tmp_path, monkeypatch):
    """`fm list` was taken down host-wide once by a strict read of every bench's config; the
    directory scan it now uses (`discover_benches`) is what `benches.total` is built on, so a
    corrupt `bench_config.toml` must dent nothing but itself -- the bench still counts."""
    benches_dir = tmp_path / "sites"
    good = benches_dir / "good.localhost"
    good.mkdir(parents=True)
    (good / "docker-compose.yml").write_text("services: {}\n")

    broken = benches_dir / "broken.localhost"
    broken.mkdir(parents=True)
    (broken / "docker-compose.yml").write_text("services: {}\n")
    (broken / "bench_config.toml").write_text("this is not [ valid toml at all")

    h = ServicesInfoHarness(tmp_path, benches_dir=benches_dir)
    h.services.docker_client.container_states.return_value = {}

    handler = h.run(monkeypatch, wants_structured_data=True)

    assert handler.printed["benches"] == {"total": 2, "running": 0}


def test_json_payload_benches_running_comes_from_one_global_docker_call_not_one_per_bench(tmp_path, monkeypatch):
    """Names and status only, one `docker ps` for the whole host: see
    `BenchService.count_benches` / `DockerClient.container_states`. No per-bench docker call,
    no image inspection -- the cost is exactly one subprocess, however many benches are on the
    box."""
    from frappe_manager.utils.helpers import get_container_name_prefix

    benches_dir = tmp_path / "sites"
    for name in ("up.localhost", "down.localhost"):
        bench_dir = benches_dir / name
        bench_dir.mkdir(parents=True)
        (bench_dir / "docker-compose.yml").write_text("services: {}\n")

    h = ServicesInfoHarness(tmp_path, benches_dir=benches_dir)
    h.services.docker_client.container_states.return_value = {
        f"{get_container_name_prefix('up.localhost')}__frappe": "running",
        f"{get_container_name_prefix('down.localhost')}__frappe": "exited",
    }

    handler = h.run(monkeypatch, wants_structured_data=True)

    assert handler.printed["benches"] == {"total": 2, "running": 1}
    h.services.docker_client.container_states.assert_called_once()


def test_json_payload_network_overlaps_defaults_empty(tmp_path, monkeypatch):
    """No collision configured on the host -> an empty dict, not a missing key."""
    monkeypatch.setattr(
        "frappe_manager.commands.services.info.shared_network_host_route_overlaps",
        lambda **k: {},
    )
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["network_overlaps"] == {}


def test_json_payload_network_overlaps_reports_the_colliding_subnet(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "frappe_manager.commands.services.info.shared_network_host_route_overlaps",
        lambda **k: {"fm-frontend-network": "10.1.0.0/16"},
    )
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["network_overlaps"] == {"fm-frontend-network": "10.1.0.0/16"}


def test_card_gets_a_leftovers_row_naming_the_network_and_the_fix(tmp_path, monkeypatch):
    """The human card, not just --json, must show the collision and the by-hand fix."""
    monkeypatch.setattr(
        "frappe_manager.commands.services.info.shared_network_host_route_overlaps",
        lambda **k: {"fm-frontend-network": "10.1.0.0/16"},
    )
    ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=False)

    facts = dict(_CardSpy.last.facts)
    assert "fm-frontend-network" in facts["network"]
    assert "10.1.0.0/16" in facts["network"]
    assert "subnet_cidr" in facts["network"]


def test_card_has_no_leftovers_row_when_nothing_overlaps(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "frappe_manager.commands.services.info.shared_network_host_route_overlaps",
        lambda **k: {},
    )
    ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=False)

    assert "network" not in dict(_CardSpy.last.facts)


def test_json_payload_proxy_gid_mismatch_defaults_to_none(tmp_path, monkeypatch):
    """No drift on this host -> `None`, not a missing key."""
    handler = ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=True)

    assert handler.printed["proxy"]["docker_gid_mismatch"] is None


def test_json_payload_reports_the_proxy_gid_mismatch(tmp_path, monkeypatch):
    h = ServicesInfoHarness(tmp_path)
    h.services.proxy_docker_gid_mismatch.return_value = (111, 112)

    handler = h.run(monkeypatch, wants_structured_data=True)

    assert handler.printed["proxy"]["docker_gid_mismatch"] == {"baked": 111, "host": 112}


def test_card_gets_a_leftovers_row_naming_the_proxy_gid_drift_and_the_fix(tmp_path, monkeypatch):
    """The human card, not just --json, must show the stale gid and the one command that fixes
    it, same as the network-overlap leftover row above."""
    h = ServicesInfoHarness(tmp_path)
    h.services.proxy_docker_gid_mismatch.return_value = (111, 112)

    h.run(monkeypatch, wants_structured_data=False)

    facts = dict(_CardSpy.last.facts)
    assert "111" in facts["proxy"]
    assert "112" in facts["proxy"]
    assert "fmx services restart nginx-proxy --recreate" in facts["proxy"]


def test_card_has_no_leftovers_row_when_the_proxy_gid_matches(tmp_path, monkeypatch):
    ServicesInfoHarness(tmp_path).run(monkeypatch, wants_structured_data=False)

    assert "proxy" not in dict(_CardSpy.last.facts)
