"""`fmx info`/`fmx list` on a parked bench (an unfinished `fmx switch`): the headline's
`parked` token, the `unfinished switch` card section, the JSON `unfinished_switch` payload, and
B18's hook-failed deploy row. See the design doc's "Decided: how fmx records..." and "Parking".
"""

from types import SimpleNamespace
from unittest.mock import patch

from frappe_manager.output_manager import railcard
from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    Deployment,
    Deployments,
    InProgressDeploy,
    SiteMigration,
)
from frappe_manager.site_manager.bench_service import BenchService
from tests.unit.site_manager.test_bench_info_json_payload import _config, _info
from tests.unit.site_manager.test_bench_info_transport_contract import (
    SITE,
    _bench_dir,
    _deploy_entry,
    _displayable,
    _listable_bench,
    _service,
    card_spy,
)

__all__ = ["card_spy"]  # re-exported fixture


# --------------------------------------------------------------------------- fmx info, human card


def test_display_info_headline_gains_the_parked_token(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    in_progress = SimpleNamespace(
        app_image="app:v2", started_at="2026-11-28T10:12:00", phase="migrate", sites={}, all_sites=False,
        backup_dir=None,
    )
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=in_progress)

    info.display_info()

    (card,) = card_spy.made
    assert "· parked" in card.meta


def test_display_info_headline_has_no_parked_token_on_a_clean_bench(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=None)

    info.display_info()

    (card,) = card_spy.made
    assert "parked" not in card.meta


def test_display_info_unfinished_switch_section_reports_target_sites_and_backups(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    in_progress = SimpleNamespace(
        app_image="app:v2",
        started_at="2026-11-28T10:12:00",
        phase="migrate",
        sites={SITE: SimpleNamespace(status="done", image="app:v2")},
        all_sites=False,
        backup_dir="~/frappe/sites/mybench/backups/deploy-x/",
    )
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=in_progress)

    info.display_info()

    (card,) = card_spy.made
    assert "unfinished switch" in card.sections
    assert card.facts["target"] == "app:v2 · stopped at migrate · 2026-11-28 10:12"
    assert card.labelled("sites") == [f"{SITE}  migrated"]
    assert card.facts["backups"] == "~/frappe/sites/mybench/backups/deploy-x/"


def test_display_info_unfinished_switch_site_row_distinguishes_every_status(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    in_progress = SimpleNamespace(
        app_image="app:v2",
        started_at="2026-11-28T10:12:00",
        phase="migrate",
        sites={SITE: SimpleNamespace(status="started", image="app:v2")},
        all_sites=False,
        backup_dir=None,
    )
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=in_progress)

    info.display_info()

    (card,) = card_spy.made
    assert card.labelled("sites") == [f"{SITE}  migrating"]
    assert "backups" not in card.facts


def test_display_info_unfinished_switch_site_absent_from_the_record_is_not_started(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    in_progress = SimpleNamespace(
        app_image="app:v2", started_at="2026-11-28T10:12:00", phase="prepare", sites={}, all_sites=False,
        backup_dir=None,
    )
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=in_progress)

    info.display_info()

    (card,) = card_spy.made
    assert card.labelled("sites") == [f"{SITE}  not started"]


def test_display_info_unfinished_switch_all_sites_reads_the_wildcard_entry(tmp_path, card_spy):
    """A custom `[switch].migrate_command` runs once for the whole bench; its one '*' entry
    stands for every site the bench serves."""
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    in_progress = SimpleNamespace(
        app_image="app:v2",
        started_at="2026-11-28T10:12:00",
        phase="migrate",
        sites={"*": SimpleNamespace(status="done", image="app:v2")},
        all_sites=True,
        backup_dir=None,
    )
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=in_progress)

    info.display_info()

    (card,) = card_spy.made
    assert card.labelled("sites") == [f"{SITE}  migrated"]


def test_display_info_has_no_unfinished_switch_section_on_a_clean_bench(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    info.bench_config.deployments = SimpleNamespace(current=None, previous=None, history=[], in_progress=None)

    info.display_info()

    (card,) = card_spy.made
    assert "unfinished switch" not in card.sections


def test_display_info_deploy_row_reports_a_failed_post_switch_hook(tmp_path, card_spy):
    """B18: a committed deploy whose after_restart hook failed must not read as a clean success."""
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    entry = _deploy_entry("app:v2", "migrated")
    entry.hook_failed = ["after_restart"]
    info.bench_config.deployments = SimpleNamespace(current=entry, previous=None, history=[entry], in_progress=None)

    info.display_info()

    (card,) = card_spy.made
    (row,) = card.labelled("history")
    assert "after_restart hook failed" in row
    assert "● current" in row


def test_display_info_deploy_row_has_no_hook_failed_text_when_nothing_failed(tmp_path, card_spy):
    info = _displayable(tmp_path)
    info.bench_config.runtime = BenchRuntime.image
    entry = _deploy_entry("app:v2", "migrated")
    info.bench_config.deployments = SimpleNamespace(current=entry, previous=None, history=[entry], in_progress=None)

    info.display_info()

    (card,) = card_spy.made
    (row,) = card.labelled("history")
    assert "hook failed" not in row


# --------------------------------------------------------------------------- fmx info, JSON


def test_unfinished_switch_is_none_on_a_clean_bench(tmp_path):
    data = _info(tmp_path).build_bench_info_data()
    assert data["unfinished_switch"] is None


def test_unfinished_switch_reports_the_parked_record(tmp_path):
    in_progress = InProgressDeploy(
        app_image="app:v2",
        from_image="app:v1",
        started_at="2026-11-28T10:12:00",
        phase="migrate",
        sites={SITE: SiteMigration(status="done", image="app:v2")},
    )
    deployments = Deployments(in_progress=in_progress)
    info = _info(tmp_path, bench_config=_config(runtime=BenchRuntime.image, deployments=deployments))

    data = info.build_bench_info_data()

    assert data["unfinished_switch"]["app_image"] == "app:v2"
    assert data["unfinished_switch"]["phase"] == "migrate"
    assert data["unfinished_switch"]["sites"] == {SITE: {"status": "done", "image": "app:v2"}}


def test_deploy_row_carries_the_hook_failed_list(tmp_path):
    entry = Deployment(
        app_image="app:v2", deployed_at="2026-11-28T10:12:00", migrate_status="migrated",
        hook_failed=["after_restart"],
    )
    deployments = Deployments(current=entry, history=[entry])
    info = _info(tmp_path, bench_config=_config(runtime=BenchRuntime.image, deployments=deployments))

    data = info.build_bench_info_data()

    assert data["deploys"][0]["hook_failed"] == ["after_restart"]


def test_deploy_row_hook_failed_defaults_to_an_empty_list(tmp_path):
    entry = Deployment(app_image="app:v2", deployed_at="2026-11-28T10:12:00", migrate_status="migrated")
    deployments = Deployments(current=entry, history=[entry])
    info = _info(tmp_path, bench_config=_config(runtime=BenchRuntime.image, deployments=deployments))

    data = info.build_bench_info_data()

    assert data["deploys"][0]["hook_failed"] == []


# --------------------------------------------------------------------------- fmx list


def test_list_benches_data_marks_a_parked_bench(tmp_path):
    path = _bench_dir(tmp_path, "a.localhost")
    in_progress = SimpleNamespace(app_image="app:v2")
    bench = _listable_bench(path, "a.localhost", deployments=SimpleNamespace(current=None, previous=None, in_progress=in_progress))
    with patch.object(BenchService, "get_bench", return_value=bench):
        (row,) = _service(tmp_path).list_benches_data()

    assert row["parked"] is True


def test_list_benches_data_parked_is_false_with_no_unfinished_switch(tmp_path):
    path = _bench_dir(tmp_path, "a.localhost")
    bench = _listable_bench(path, "a.localhost")  # deployments=None by default

    with patch.object(BenchService, "get_bench", return_value=bench):
        (row,) = _service(tmp_path).list_benches_data()

    assert row["parked"] is False


def test_list_benches_view_headline_gains_the_parked_token(tmp_path, monkeypatch, card_spy):
    monkeypatch.setattr(railcard, "cards", lambda items: items)
    service = _service(tmp_path)
    row = {
        "name": "a.localhost",
        "error": None,
        "sites": [SITE],
        "status": "active",
        "runtime": "image",
        "environment": "prod",
        "restart_policy": "no",
        "apps": ["frappe"],
        "deployed_image": "app:v2",
        "base_image": None,
        "apps_from": None,
        "alias_domains": [],
        "path": "/benches/a.localhost",
        "parked": True,
    }
    with patch.object(BenchService, "list_benches_data", return_value=[row]):
        (card,) = service.list_benches_view()

    assert "· parked" in card.meta


def test_list_benches_view_headline_has_no_parked_token_when_clean(tmp_path, monkeypatch, card_spy):
    monkeypatch.setattr(railcard, "cards", lambda items: items)
    service = _service(tmp_path)
    row = {
        "name": "a.localhost",
        "error": None,
        "sites": [SITE],
        "status": "active",
        "runtime": "image",
        "environment": "prod",
        "restart_policy": "no",
        "apps": ["frappe"],
        "deployed_image": "app:v2",
        "base_image": None,
        "apps_from": None,
        "alias_domains": [],
        "path": "/benches/a.localhost",
        "parked": False,
    }
    with patch.object(BenchService, "list_benches_data", return_value=[row]):
        (card,) = service.list_benches_view()

    assert "parked" not in card.meta


def test_list_benches_data_marks_a_bench_with_leftovers(tmp_path, monkeypatch):
    from frappe_manager.site_manager.modules.leftovers import BenchLeftovers

    path = _bench_dir(tmp_path, "a.localhost")
    bench = _listable_bench(path, "a.localhost")
    monkeypatch.setattr(
        "frappe_manager.site_manager.bench_service.check_leftovers",
        lambda b, **kw: BenchLeftovers(jobs_paused_untracked=True),
    )
    with patch.object(BenchService, "get_bench", return_value=bench):
        (row,) = _service(tmp_path).list_benches_data()

    assert row["leftovers"] is True


def test_list_benches_data_leftovers_is_false_on_a_clean_bench(tmp_path, monkeypatch):
    from frappe_manager.site_manager.modules.leftovers import BenchLeftovers

    path = _bench_dir(tmp_path, "a.localhost")
    bench = _listable_bench(path, "a.localhost")
    monkeypatch.setattr(
        "frappe_manager.site_manager.bench_service.check_leftovers", lambda b, **kw: BenchLeftovers()
    )
    with patch.object(BenchService, "get_bench", return_value=bench):
        (row,) = _service(tmp_path).list_benches_data()

    assert row["leftovers"] is False


def test_list_benches_view_headline_gains_the_leftovers_token(tmp_path, monkeypatch, card_spy):
    monkeypatch.setattr(railcard, "cards", lambda items: items)
    service = _service(tmp_path)
    row = {
        "name": "a.localhost",
        "error": None,
        "sites": [SITE],
        "status": "active",
        "runtime": "image",
        "environment": "prod",
        "restart_policy": "no",
        "apps": ["frappe"],
        "deployed_image": "app:v2",
        "base_image": None,
        "apps_from": None,
        "alias_domains": [],
        "path": "/benches/a.localhost",
        "parked": False,
        "leftovers": True,
    }
    with patch.object(BenchService, "list_benches_data", return_value=[row]):
        (card,) = service.list_benches_view()

    assert "· leftovers" in card.meta


def test_list_benches_view_headline_has_no_leftovers_token_when_clean(tmp_path, monkeypatch, card_spy):
    monkeypatch.setattr(railcard, "cards", lambda items: items)
    service = _service(tmp_path)
    row = {
        "name": "a.localhost",
        "error": None,
        "sites": [SITE],
        "status": "active",
        "runtime": "image",
        "environment": "prod",
        "restart_policy": "no",
        "apps": ["frappe"],
        "deployed_image": "app:v2",
        "base_image": None,
        "apps_from": None,
        "alias_domains": [],
        "path": "/benches/a.localhost",
        "parked": False,
        "leftovers": False,
    }
    with patch.object(BenchService, "list_benches_data", return_value=[row]):
        (card,) = service.list_benches_view()

    assert "leftovers" not in card.meta
