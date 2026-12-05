"""`fmx switch --json`'s success shape: `_switch_result` (frappe_manager/commands/deploy.py).

Nothing exercised this function before: it reads straight off the bench's own config and compose
files (never re-inspects anything), merging the main compose's service status with the workers
compose's -- when the worker containers answer, their own status wins over whatever the main
compose's `docker compose ps` already said for the same service name.
"""

from unittest.mock import MagicMock

import pytest

from frappe_manager.commands.deploy import _switch_result
from frappe_manager.docker import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.site_manager.bench_config import Deployment

pytestmark = pytest.mark.timeout(15)

TAG = "reg.example/shop:v2"
DIGEST_TAG = "reg.example/shop@sha256:" + "a" * 64


def _bench(
    *,
    current=None,
    site_names=("shop.localhost",),
    services=("frappe", "nginx"),
    worker_services=(),
    workers_exist=False,
    main_status=None,
    worker_statuses=None,
    container_names=None,
    worker_status_raises=False,
):
    bench = MagicMock()
    bench.bench_config.deployments.current = current
    bench.bench_config.site_names = list(site_names)

    bench.compose_file_manager.get_services_list.return_value = list(services)
    bench.docker_ops.get_services_running_status.return_value = main_status or {}

    bench.workers.compose_file_manager.exists.return_value = workers_exist
    bench.workers.compose_file_manager.get_services_list.return_value = list(worker_services)
    bench.workers.compose_file_manager.get_container_names.return_value = container_names or {}
    if worker_status_raises:
        bench.workers.docker_client.compose.get_all_services_status.side_effect = DockerException(
            ["docker", "compose", "ls"], SubprocessOutput([], ["down"], ["down"], 1)
        )
    else:
        bench.workers.docker_client.compose.get_all_services_status.return_value = worker_statuses or []
    return bench


class TestNoCurrentDeployment:
    def test_no_recorded_deployment_omits_every_deploy_key(self):
        """A bench with no `[deployments].current` (never switched) reports services only --
        image/deploy_id/digest/sites_migrated have nothing to read off."""
        bench = _bench(current=None, main_status={"frappe": "running", "nginx": "running"})
        result = _switch_result(bench)
        assert "image" not in result
        assert "deploy_id" not in result
        assert "digest" not in result
        assert "sites_migrated" not in result
        assert result["services"] == [
            {"service": "frappe", "state": "running"},
            {"service": "nginx", "state": "running"},
        ]


class TestImageAndDigest:
    def test_a_tag_only_image_reports_no_digest_key(self):
        current = Deployment(app_image=TAG, deployed_at="t1", migrate_status="skipped")
        bench = _bench(current=current)
        result = _switch_result(bench)
        assert result["image"] == TAG
        assert "digest" not in result

    def test_a_digest_pinned_image_reports_its_digest(self):
        current = Deployment(app_image=DIGEST_TAG, deployed_at="t1", migrate_status="skipped")
        bench = _bench(current=current)
        result = _switch_result(bench)
        assert result["digest"] == "sha256:" + "a" * 64

    def test_deploy_id_is_the_deployed_at_timestamp(self):
        current = Deployment(app_image=TAG, deployed_at="2026-01-02T03:04:05+00:00", migrate_status="skipped")
        bench = _bench(current=current)
        result = _switch_result(bench)
        assert result["deploy_id"] == "2026-01-02T03:04:05+00:00"


class TestSitesMigrated:
    def test_migrated_status_lists_every_site_the_bench_serves(self):
        current = Deployment(app_image=TAG, deployed_at="t1", migrate_status="migrated")
        bench = _bench(current=current, site_names=("shop.localhost", "www.shop.localhost"))
        result = _switch_result(bench)
        assert result["sites_migrated"] == ["shop.localhost", "www.shop.localhost"]

    def test_skipped_migrate_reports_no_sites_migrated(self):
        current = Deployment(app_image=TAG, deployed_at="t1", migrate_status="skipped")
        bench = _bench(current=current, site_names=("shop.localhost",))
        result = _switch_result(bench)
        assert result["sites_migrated"] == []

    def test_a_rollback_record_also_reports_no_sites_migrated(self):
        """Only the literal string 'migrated' counts; 'rollback' and 'failed' are not that."""
        current = Deployment(app_image=TAG, deployed_at="t1", migrate_status="rollback")
        bench = _bench(current=current)
        result = _switch_result(bench)
        assert result["sites_migrated"] == []


class TestServicesMerge:
    def test_no_workers_compose_reports_only_the_main_compose_services(self):
        bench = _bench(
            services=("frappe", "nginx"),
            workers_exist=False,
            main_status={"frappe": "running", "nginx": "running"},
        )
        result = _switch_result(bench)
        assert [row["service"] for row in result["services"]] == ["frappe", "nginx"]

    def test_worker_services_are_added_to_the_reported_set(self):
        bench = _bench(
            services=("frappe", "nginx"),
            workers_exist=True,
            worker_services=("worker-default", "worker-short"),
            main_status={"frappe": "running", "nginx": "running"},
        )
        result = _switch_result(bench)
        names = sorted(row["service"] for row in result["services"])
        assert names == ["frappe", "nginx", "worker-default", "worker-short"]

    def test_services_are_sorted_alphabetically(self):
        bench = _bench(services=("nginx", "frappe"), main_status={"frappe": "running", "nginx": "running"})
        result = _switch_result(bench)
        assert [row["service"] for row in result["services"]] == ["frappe", "nginx"]

    def test_a_service_with_no_known_state_reports_none_not_missing(self):
        bench = _bench(services=("frappe",), main_status={})
        result = _switch_result(bench)
        assert result["services"] == [{"service": "frappe", "state": None}]

    def test_worker_container_status_overrides_the_main_composes_status_for_the_same_service(self):
        """The workers compose can report a worker container's OWN live state (e.g. mid-restart)
        more precisely than the main compose's status for the same logical service name."""
        bench = _bench(
            services=("frappe", "nginx"),
            workers_exist=True,
            worker_services=("worker-default",),
            main_status={"frappe": "running", "nginx": "running", "worker-default": "exited"},
            container_names={"worker-default": "shop-worker-default"},
            worker_statuses=[{"Name": "shop-worker-default", "Service": "worker-default", "State": "running"}],
        )
        result = _switch_result(bench)
        by_service = {row["service"]: row["state"] for row in result["services"]}
        assert by_service["worker-default"] == "running"

    def test_a_status_whose_container_name_is_not_a_worker_container_is_not_applied(self):
        """`get_all_services_status` can report services fm never asked about (e.g. a leftover
        container); only names in THIS bench's own worker container map are trusted."""
        bench = _bench(
            services=("frappe",),
            workers_exist=True,
            worker_services=("worker-default",),
            main_status={"frappe": "running", "worker-default": "exited"},
            container_names={"worker-default": "shop-worker-default"},
            worker_statuses=[{"Name": "some-other-container", "Service": "worker-default", "State": "running"}],
        )
        result = _switch_result(bench)
        by_service = {row["service"]: row["state"] for row in result["services"]}
        assert by_service["worker-default"] == "exited"

    def test_a_docker_exception_reading_worker_status_is_swallowed_and_the_main_status_stands(self):
        bench = _bench(
            services=("frappe",),
            workers_exist=True,
            worker_services=("worker-default",),
            main_status={"frappe": "running", "worker-default": "exited"},
            worker_status_raises=True,
        )
        result = _switch_result(bench)
        by_service = {row["service"]: row["state"] for row in result["services"]}
        assert by_service["worker-default"] == "exited"
