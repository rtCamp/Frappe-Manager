"""`fm info --json` structured payload (`BenchInfo.build_bench_info_data`).

`display_info` renders a rich card whose facts are markup strings and glyphs
(`● running`, `"not enabled"`, `"1.8 GB"`). The JSON payload defended here must carry the
same facts as plain data instead: service state as the raw string a docker inspect returns,
sizes as ints, booleans as booleans -- never a rendered display string, and never the bare
`display_info(); print_data(card.render())` path that used to leak `<Group object at 0x...>`
through `json.dumps(default=str)`.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from frappe_manager.site_manager.bench_config import (
    BenchConfig,
    BenchRuntime,
    FMBenchEnvType,
    SSLOperationRecord,
    resolve_primary_site,
)
from frappe_manager.site_manager.modules.bench_info import BenchInfo
from frappe_manager.ssl_manager import SUPPORTED_SSL_TYPES

BENCH = "bench.localhost"
SITE = "web.example.com"
ADMIN_PW = "admin-pass"


class _ConfigDouble(SimpleNamespace):
    """The real BenchConfig derives this once so `fm info` and `fm auth status` cannot disagree
    about a per-site override. A property, not a precomputed list: tests attach a site's auth after
    building the config, exactly as a config loaded then edited would."""

    @property
    def sites_with_own_auth(self) -> list[str]:
        return [name for name, entry in (self.sites or {}).items() if entry.auth is not None]

    def effective_upload_limit(self, site: str) -> str:
        entry = (self.sites or {}).get(site)
        own = getattr(entry, "upload_limit", None) if entry else None
        return own if own is not None else self.upload_limit

    def sites_with_own_upload_limit(self) -> list[str]:
        return [name for name, entry in (self.sites or {}).items() if getattr(entry, "upload_limit", None) is not None]


def _config(*, sites=None, **over):
    """Minimal duck-typed BenchConfig, same shape as the display_info pin
    (test_bench_info_transport_contract.py) trimmed to what build_bench_info_data reads."""
    recorded = {SITE: None} if sites is None else sites
    resolved = resolve_primary_site(BENCH, recorded)
    base = {
        "runtime": BenchRuntime.mount,
        "environment_type": FMBenchEnvType.prod,
        "restart_policy": SimpleNamespace(value="unless-stopped"),
        "admin_pass": ADMIN_PW,
        "deployments": None,
        "base_image": None,
        "apps_from": None,
        "admin_tools": False,
        "auth": None,
        "prune": None,
        "switch": None,
        "upload_limit": "50M",
        "sites": {
            site: SimpleNamespace(
                database=database, alias_domains=[], auth=None, serve_admin_tools=None, upload_limit=None
            )
            for site, database in recorded.items()
        }
        or None,
        "root_path": "/nonexistent-bench-root",
        "name": BENCH,
        "site_names": list(recorded) or [BENCH],
        "primary_site": resolved,
        "get_database_config": lambda site=None: recorded.get(site or resolved),
        "get_database": lambda site=None: SimpleNamespace(type=SimpleNamespace(value="mariadb")),
    }
    base.update(over)
    config = _ConfigDouble(**base)
    config.serves_admin_tools = lambda site: BenchConfig.serves_admin_tools(config, site)
    return config


def _info(tmp_path, **over):
    kwargs = {
        "bench_name": BENCH,
        "bench_path": tmp_path,
        "bench_config": _config(),
        "services": MagicMock(),
        "compose_file_manager": MagicMock(),
        "workers": MagicMock(),
        "admin_tools": MagicMock(),
        "certificate_manager": MagicMock(),
        "get_db_connection_info_fn": MagicMock(return_value={"name": "db", "password": "dbpass"}),
        "has_certificate_fn": MagicMock(return_value=False),
        "is_running_fn": MagicMock(return_value=True),
        "get_services_running_status_fn": MagicMock(return_value={"nginx": "running"}),
        "unmanaged_site_dirs_fn": MagicMock(return_value=[]),
        "docker_client": None,
        "output_handler": MagicMock(wants_structured_data=True),
    }
    kwargs.update(over)
    info = BenchInfo(**kwargs)
    info.compose_file_manager.get_container_names.return_value = {}
    info.workers.compose_file_manager.get_container_names.return_value = {}
    info.workers.docker_client.compose.get_all_services_status.return_value = []
    info.admin_tools.compose_file_manager.exists.return_value = False
    info.get_bench_apps = MagicMock(return_value=[{"name": "frappe", "ref": "version-15", "commit": "abc123"}])
    return info


def test_service_state_is_the_raw_string_not_a_rendered_dot(tmp_path):
    """The card renders `status_dot(state)` (a glyph); the payload must carry the bare state."""
    data = _info(tmp_path).build_bench_info_data()
    assert data["services"] == {"bench": {"nginx": "running"}, "workers": {}, "tools": {}}


def test_a_sites_own_engine_is_reported_even_when_it_differs_from_mariadb(tmp_path):
    """B3/B5: `external_database: null` alone cannot tell mariadb from fm's own postgres --
    `database` is the one field that carries the engine `--db-type` set at create."""
    info = _info(
        tmp_path,
        bench_config=_config(get_database=lambda site=None: SimpleNamespace(type=SimpleNamespace(value="postgres"))),
    )
    data = info.build_bench_info_data()
    assert data["sites"][0]["database"] == "postgres"


def test_an_external_database_reports_its_host_and_port(tmp_path):
    """B4/B5/B9: a site on an external server carries that server's address, never fm's own
    mariadb container, regardless of which engine it is."""
    info = _info(
        tmp_path,
        bench_config=_config(
            sites={SITE: SimpleNamespace(host="db.example.com", resolved_port=5432)},
            get_database=lambda site=None: SimpleNamespace(type=SimpleNamespace(value="postgres")),
        ),
    )
    data = info.build_bench_info_data()
    assert data["sites"][0]["external_database"] == {"host": "db.example.com", "port": 5432}


def test_fms_own_server_reports_no_external_database(tmp_path):
    """Negative control: a site with no recorded external endpoint reports `None`, not fm's own
    container's address -- `external_database` answers "whose server", not "which address"."""
    data = _info(tmp_path).build_bench_info_data()
    assert data["sites"][0]["external_database"] is None


def test_a_bench_only_bench_reports_no_sites_and_no_url(tmp_path):
    """B13: `--bench-only` records no site at all; the payload must not invent one -- `sites` is
    empty and `url` is `None`, not a guess at what the bench would serve."""
    data = _info(tmp_path, bench_config=_config(sites={})).build_bench_info_data()
    assert data["sites"] == []
    assert data["url"] is None


def test_admin_and_database_credentials_are_plain_fields_per_site(tmp_path):
    data = _info(tmp_path).build_bench_info_data()
    assert data["admin_credentials"] == [
        {"site": SITE, "user": "administrator", "password": ADMIN_PW}
    ]
    assert data["database_credentials"] == [{"site": SITE, "name": "db", "password": "dbpass"}]


def test_with_no_recorded_password_the_payload_carries_none_not_a_markup_phrase(tmp_path):
    """The card and the payload share `_admin_password_for`; only `_shown_admin_password` renders
    the "not recorded" phrase, and only for the card. A site the builder finds no password for must
    yield None (JSON null) here, never the literal `"[fm.muted]not recorded[/fm.muted]"` string --
    markup leaking into a machine-readable payload is invisible until something tries to parse it."""
    import json

    info = _info(tmp_path, bench_config=_config(admin_pass=None))
    data = info.build_bench_info_data()
    assert data["admin_credentials"] == [{"site": SITE, "user": "administrator", "password": None}]
    assert "not recorded" not in json.dumps(data)


def test_site_row_without_its_own_limit_reports_the_bench_default_as_inherited(tmp_path):
    data = _info(tmp_path).build_bench_info_data()
    assert data["sites"] == [
        {
            "name": SITE,
            "primary": True,
            "database": "mariadb",
            "external_database": None,
            "upload_limit": "50M",
            "upload_limit_own": False,
        }
    ]


def test_site_row_with_its_own_limit_reports_it_as_its_own(tmp_path):
    info = _info(tmp_path)
    info.bench_config.sites[SITE].upload_limit = "10M"

    data = info.build_bench_info_data()

    row = data["sites"][0]
    assert row["upload_limit"] == "10M"
    assert row["upload_limit_own"] is True


def test_https_disabled_is_a_boolean_not_the_not_enabled_string(tmp_path):
    data = _info(tmp_path).build_bench_info_data()
    assert data["https"] == {"enabled": False, "type": None, "challenge_type": None, "expires_at": None}


def test_https_certificates_carry_each_domains_own_expiry_not_just_the_primarys(tmp_path):
    """A bench serving two domains with separately issued certificates must report each
    domain's own expiry, not collapse both into the single `expires_at` field."""
    second_site = "api.example.com"
    expiry_a = datetime(2026, 1, 1, 0, 0, 0, tzinfo=UTC)
    expiry_b = datetime(2026, 1, 1, 0, 0, 2, tzinfo=UTC)
    config = _config(domains=[SITE, second_site], ssl_certificates=[])
    config.get_primary_certificate = MagicMock(return_value=SimpleNamespace(ssl_type=SUPPORTED_SSL_TYPES.dev))
    info = _info(tmp_path, bench_config=config, has_certificate_fn=MagicMock(return_value=True))
    info.certificate_manager.get_certificate_expiry.return_value = expiry_a
    info.certificate_manager.list_certificates.return_value = [
        {
            "domain": SITE,
            "ssl_type": "dev",
            "challenge_type": None,
            "exists": True,
            "expiry_date": expiry_a,
            "days_until_expiry": 10,
            "needs_renewal": False,
        },
        {
            "domain": second_site,
            "ssl_type": "dev",
            "challenge_type": None,
            "exists": True,
            "expiry_date": expiry_b,
            "days_until_expiry": 10,
            "needs_renewal": False,
        },
    ]

    data = info.build_bench_info_data()

    assert data["https"]["expires_at"] == expiry_a.isoformat()
    assert data["https"]["certificates"] == [
        {"domain": SITE, "expires_at": expiry_a.isoformat()},
        {"domain": second_site, "expires_at": expiry_b.isoformat()},
    ]


def test_apps_carry_name_ref_and_commit_as_a_structured_row(tmp_path):
    data = _info(tmp_path).build_bench_info_data()
    assert data["apps"] == [{"name": "frappe", "ref": "version-15", "commit": "abc123"}]


def test_disk_sizes_are_ints_not_formatted_strings(tmp_path):
    data = _info(tmp_path).build_bench_info_data()
    assert isinstance(data["disk"]["stale_backup_bytes"], int)
    assert isinstance(data["disk"]["log_rotate_threshold_bytes"], int)
    assert isinstance(data["disk"]["actionable"], bool)


def test_no_value_is_a_rich_object_or_a_path(tmp_path):
    """Every leaf must already be JSON-native: this is the backstop the address-leak bug needed."""
    import json

    data = _info(tmp_path).build_bench_info_data()
    dumped = json.dumps(data)  # raises TypeError on anything json can't natively encode
    assert "object at 0x" not in dumped


def test_display_info_hands_the_structured_payload_to_a_handler_that_wants_it(tmp_path, monkeypatch):
    """The wiring under test: `wants_structured_data=True` must route to the data builder, not
    `card.render()`."""
    from frappe_manager.output_manager import railcard

    class _CardSpy:
        def __init__(self, *a, **k):
            pass

        def section(self, *a, **k):
            return self

        def fact(self, *a, **k):
            return self

        def render(self):
            return "<rendered card>"

    monkeypatch.setattr(railcard, "Card", _CardSpy)
    info = _info(tmp_path)

    info.display_info()

    printed = info.output.print_data.call_args.args[0]
    assert printed != "<rendered card>"
    assert printed["name"] == BENCH


def test_display_info_hands_the_card_itself_to_a_handler_that_does_not_want_data(tmp_path, monkeypatch):
    """The human path gets the card, not a drawing of it: sinks mask by field, and a rendering
    has no fields left to mask."""
    from frappe_manager.output_manager import railcard

    made: list[object] = []

    class _CardSpy:
        def __init__(self, *a, **k):
            made.append(self)

        def section(self, *a, **k):
            return self

        def fact(self, *a, **k):
            return self

        def render(self):
            return "<rendered card>"

    monkeypatch.setattr(railcard, "Card", _CardSpy)
    info = _info(tmp_path, output_handler=MagicMock(wants_structured_data=False))

    info.display_info()

    printed = info.output.print_data.call_args.args[0]
    assert printed in made
    assert printed != "<rendered card>"


def test_leftovers_payload_reports_paused_jobs_maintenance_scheduler_and_drifted_containers(tmp_path, monkeypatch):
    from frappe_manager.site_manager.modules import bench_info
    from frappe_manager.site_manager.modules.leftovers import BenchLeftovers

    monkeypatch.setattr(
        bench_info,
        "check_leftovers",
        lambda info, lock_held_by_caller=False: BenchLeftovers(
            jobs_paused_untracked=True, maintenance_on=True, scheduler_paused=True, mismatched={"workers": ["long-worker"]}
        ),
    )
    data = _info(tmp_path).build_bench_info_data()
    assert data["leftovers"] == {
        "jobs_paused_untracked": True,
        "maintenance_on": True,
        "maintenance_abandoned": False,
        "scheduler_paused": True,
        "mismatched_containers": ["long-worker"],
        "python_split": None,
        "stale_started_jobs": 0,
        "flow_server_unmanaged": False,
    }


def test_leftovers_payload_is_clean_on_a_bench_with_nothing_abandoned(tmp_path, monkeypatch):
    from frappe_manager.site_manager.modules import bench_info
    from frappe_manager.site_manager.modules.leftovers import BenchLeftovers

    monkeypatch.setattr(bench_info, "check_leftovers", lambda info, lock_held_by_caller=False: BenchLeftovers())
    data = _info(tmp_path).build_bench_info_data()
    assert data["leftovers"] == {
        "jobs_paused_untracked": False,
        "maintenance_on": False,
        "maintenance_abandoned": False,
        "scheduler_paused": False,
        "mismatched_containers": [],
        "python_split": None,
        "stale_started_jobs": 0,
        "flow_server_unmanaged": False,
    }


def test_jobs_paused_at_is_absent_by_default_and_carries_the_record_when_set(tmp_path):
    assert _info(tmp_path).build_bench_info_data()["jobs_paused_at"] is None

    info = _info(tmp_path, bench_config=_config(jobs=SimpleNamespace(paused_at="2026-12-01T22:10:00+00:00")))
    assert info.build_bench_info_data()["jobs_paused_at"] == "2026-12-01T22:10:00+00:00"


def test_unfinished_ssl_is_absent_by_default_and_carries_pending_records_when_set(tmp_path):
    """P2: `fmx info --json` must carry `[ssl.pending]` the same way it already carries
    `[site_creation]` as `unfinished_create` -- a scripted check reading the payload had no way
    to see an interrupted `fmx ssl add`/`remove` otherwise."""
    assert _info(tmp_path).build_bench_info_data()["unfinished_ssl"] is None

    record = SSLOperationRecord(
        domain="shop.example.com", action="add", ssl_type="letsencrypt", started_at="2026-01-01T00:00:00+00:00"
    )
    info = _info(tmp_path, bench_config=_config(ssl_pending={"shop.example.com": record}))
    assert info.build_bench_info_data()["unfinished_ssl"] == {"shop.example.com": record.model_dump()}


def test_newer_is_null_when_nothing_is_running_or_the_reference_is_pinned_by_digest(tmp_path):
    """No running digest (bench not up) or a digest-pinned reference: nothing to compare, so the
    payload says so with a bare null rather than a dict with nothing in it."""
    info = _info(tmp_path, docker_client=MagicMock())
    info.get_running_image = MagicMock(return_value=(None, None))
    assert info.build_bench_info_data()["newer"] is None

    info.get_running_image = MagicMock(return_value=("ghcr.io/acme/frappe@sha256:" + "11" * 32, "sha256:" + "11" * 32))
    assert info.build_bench_info_data()["newer"] is None


def test_newer_reads_the_cache_by_default_and_never_contacts_the_registry(tmp_path, monkeypatch):
    """`--json` answers the same question as the card's `newer` row: fm's last-seen published
    digest, when it was learned, and whether that differs from what is running -- read from the
    cache, not a live call, unless ``check_registry`` says otherwise."""
    from frappe_manager.site_manager.modules import bench_info

    checked_at = "2026-12-01T22:10:00+00:00"
    monkeypatch.setattr(bench_info, "read_registry_cache", lambda ref: ("sha256:" + "ab" * 32, checked_at))

    info = _info(tmp_path, docker_client=MagicMock())
    info.get_running_image = MagicMock(return_value=("ghcr.io/acme/frappe:v1", "sha256:" + "11" * 32))

    assert info.build_bench_info_data()["newer"] == {
        "digest": "sha256:" + "ab" * 32,
        "checked_at": checked_at,
        "newer": True,
        "asked": False,
    }
    info.docker_client.registry_digest.assert_not_called()


def test_newer_is_not_newer_when_the_cached_digest_matches_the_running_one(tmp_path, monkeypatch):
    from frappe_manager.site_manager.modules import bench_info

    checked_at = "2026-12-01T22:10:00+00:00"
    monkeypatch.setattr(bench_info, "read_registry_cache", lambda ref: ("sha256:" + "11" * 32, checked_at))

    info = _info(tmp_path, docker_client=MagicMock())
    info.get_running_image = MagicMock(return_value=("ghcr.io/acme/frappe:v1", "sha256:" + "11" * 32))

    assert info.build_bench_info_data()["newer"] == {
        "digest": "sha256:" + "11" * 32,
        "checked_at": checked_at,
        "newer": False,
        "asked": False,
    }


def test_newer_carries_a_clear_never_checked_state_with_no_digest_and_no_timestamp(tmp_path, monkeypatch):
    """Nothing has ever checked this reference: the payload must say so plainly rather than
    omitting the key or answering a bare null indistinguishable from "up to date"."""
    from frappe_manager.site_manager.modules import bench_info

    monkeypatch.setattr(bench_info, "read_registry_cache", lambda ref: None)

    info = _info(tmp_path, docker_client=MagicMock())
    info.get_running_image = MagicMock(return_value=("ghcr.io/acme/frappe:v1", "sha256:" + "11" * 32))

    assert info.build_bench_info_data()["newer"] == {"digest": None, "checked_at": None, "newer": False, "asked": False}


def test_check_registry_true_asks_the_registry_live_and_writes_the_cache(tmp_path, monkeypatch):
    from frappe_manager.site_manager.modules import bench_info

    writes = []
    monkeypatch.setattr(bench_info, "read_registry_cache", lambda ref: None)
    monkeypatch.setattr(bench_info, "write_registry_cache", lambda ref, digest: writes.append((ref, digest)))

    info = _info(tmp_path, docker_client=MagicMock())
    info.get_running_image = MagicMock(return_value=("ghcr.io/acme/frappe:v1", "sha256:" + "11" * 32))
    info.docker_client.registry_digest.return_value = "sha256:" + "ab" * 32

    data = info.build_bench_info_data(check_registry=True)

    info.docker_client.registry_digest.assert_called_once_with("ghcr.io/acme/frappe:v1")
    assert writes == [("ghcr.io/acme/frappe:v1", "sha256:" + "ab" * 32)]
    assert data["newer"]["digest"] == "sha256:" + "ab" * 32
    assert data["newer"]["newer"] is True
    assert data["newer"]["checked_at"]  # a real timestamp, not blank
