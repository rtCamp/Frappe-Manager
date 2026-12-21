"""B28: a kill mid-`fmx ssl add` can leave a certificate live (symlinked, serving) with no
`[[ssl.certificates]]` entry to tell `fmx ssl renew` it exists, so it silently expires unrenewed.
A kill mid-`fmx ssl remove` can leave the proxy's cert files gone without the proxy told to drop
them, so its next reload can fail. `[ssl.pending]` (`BenchConfig.begin_ssl_operation`/
`end_ssl_operation`) is written BEFORE either does anything irreversible and cleared only by the
SAME save that records the operation's own outcome -- these tests pin that order by raising at
each real kill point and asserting what survives on `bench_config` afterwards.
"""

from pathlib import Path
from unittest.mock import MagicMock, call

import pytest

from frappe_manager.site_manager.bench_config import BenchConfig, FMBenchEnvType, SSLOperationRecord
from frappe_manager.ssl_manager import SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.certificate import SSLCertificate
from frappe_manager.ssl_manager.certificate_exceptions import SSLCertificateNotFoundError
from frappe_manager.ssl_manager.ssl_certificate_manager import SSLCertificateManager

DOMAIN = "example.com"


def _bench_config(tmp_path, **kw) -> BenchConfig:
    return BenchConfig(
        name=DOMAIN,
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=tmp_path / "bench_config.toml",
        **kw,
    )


def _manager(tmp_path, bench_config, mock_output_handler, service=None, certificates=None):
    service = service or MagicMock()
    service.generate_certificate.return_value = (Path("/key.pem"), Path("/fullchain.pem"))
    service.remove_certificate.return_value = True
    link_manager = MagicMock()
    link_manager.unlink_certificate.return_value = None
    link_manager.link_certificate.return_value = None
    nginx_controller = MagicMock()
    storage_config = MagicMock()
    storage_config.ssl_dir = tmp_path
    storage_config.vhostd_dir = tmp_path / "vhostd"
    (tmp_path / "vhostd").mkdir(exist_ok=True)

    manager = SSLCertificateManager(
        certificates=certificates if certificates is not None else [],
        service_factory=lambda *a, **k: service,
        link_manager=link_manager,
        nginx_controller=nginx_controller,
        storage_config=storage_config,
        output_handler=mock_output_handler,
        config_save_callback=bench_config.save_count_callback,
        bench_config=bench_config,
    )
    return manager, service, link_manager, nginx_controller


@pytest.fixture
def bench_config(tmp_path):
    bc = _bench_config(tmp_path)
    bc.save_count_callback = MagicMock()
    return bc


class TestAddCertificatePendingRecord:
    def test_pending_is_saved_before_any_certificate_is_generated(self, tmp_path, bench_config, mock_output_handler):
        """Kill point 1: the process dies while acme.sh is issuing the certificate. The marker
        must already be on disk by then, or an interrupted add is invisible."""
        service = MagicMock()
        service.generate_certificate.side_effect = RuntimeError("killed mid-issuance")
        manager, service, *_ = _manager(tmp_path, bench_config, mock_output_handler, service=service)
        cert = SSLCertificate(domain=DOMAIN, ssl_type=SUPPORTED_SSL_TYPES.dev)

        with pytest.raises(RuntimeError):
            manager.add_certificate(cert, test_ca=False)

        assert bench_config.ssl_pending[DOMAIN].action == "add"
        assert bench_config.ssl_pending[DOMAIN].ssl_type == "dev"
        assert bench_config.save_count_callback.call_count == 1
        assert cert not in bench_config.ssl_certificates

    def test_a_restart_failure_leaves_the_pending_record_and_no_final_save(
        self, tmp_path, bench_config, mock_output_handler
    ):
        """Kill point 2: the certificate is already symlinked (live) when the proxy restart
        itself dies. The record must survive -- it is the only thing left that says this
        certificate exists -- and the save that would have recorded it as live must not run."""
        manager, service, link_manager, nginx_controller = _manager(tmp_path, bench_config, mock_output_handler)
        nginx_controller.restart.side_effect = RuntimeError("killed mid-restart")
        cert = SSLCertificate(domain=DOMAIN, ssl_type=SUPPORTED_SSL_TYPES.dev)

        with pytest.raises(RuntimeError):
            manager.add_certificate(cert, test_ca=False)

        link_manager.link_certificate.assert_called_once()
        assert bench_config.ssl_pending[DOMAIN].action == "add"
        assert bench_config.save_count_callback.call_count == 1
        assert cert not in bench_config.ssl_certificates

    def test_a_completed_add_clears_pending_in_the_same_save_that_records_the_certificate(
        self, tmp_path, bench_config, mock_output_handler
    ):
        """The success path: the SAME `config_save_callback()` call that records the new
        `[[ssl.certificates]]` entry is the one that clears `[ssl.pending]` -- never two saves
        that could land on either side of a kill."""
        snapshots = []
        manager, service, *_ = _manager(tmp_path, bench_config, mock_output_handler)
        bench_config.save_count_callback.side_effect = lambda print_message=True: snapshots.append(
            (dict(bench_config.ssl_pending), list(bench_config.ssl_certificates))
        )
        cert = SSLCertificate(domain=DOMAIN, ssl_type=SUPPORTED_SSL_TYPES.dev)
        manager.certificates = bench_config.ssl_certificates

        manager.add_certificate(cert, test_ca=False)

        assert len(snapshots) == 2
        first_pending, first_certs = snapshots[0]
        assert first_pending[DOMAIN].action == "add"
        assert first_certs == []
        second_pending, second_certs = snapshots[1]
        assert second_pending == {}
        assert cert in second_certs

    def test_test_ca_never_writes_a_pending_record(self, tmp_path, bench_config, mock_output_handler):
        """A --test-ca rehearsal touches nothing persistent, `[ssl.pending]` included."""
        manager, *_ = _manager(tmp_path, bench_config, mock_output_handler)
        cert = SSLCertificate(domain=DOMAIN, ssl_type=SUPPORTED_SSL_TYPES.dev)

        manager.add_certificate(cert, test_ca=True)

        assert bench_config.ssl_pending == {}
        bench_config.save_count_callback.assert_not_called()

    def test_the_begin_marker_save_is_quiet(self, tmp_path, bench_config, mock_output_handler):
        """P2: the in-progress marker is internal bookkeeping, not a config change worth
        announcing -- `output.effect("SSL certificate added for ...")` reports the real outcome
        once it lands, same as every other marker save (see save_bench_config)."""
        manager, *_ = _manager(tmp_path, bench_config, mock_output_handler)
        cert = SSLCertificate(domain=DOMAIN, ssl_type=SUPPORTED_SSL_TYPES.dev)
        manager.certificates = bench_config.ssl_certificates

        manager.add_certificate(cert, test_ca=False)

        begin_call, success_call = bench_config.save_count_callback.call_args_list
        assert begin_call == call(print_message=False)
        assert success_call == call()


class TestRemoveCertificatePendingRecord:
    def _existing_cert(self):
        return SSLCertificate(domain=DOMAIN, ssl_type=SUPPORTED_SSL_TYPES.dev)

    def test_pending_is_saved_before_the_first_destructive_step(self, tmp_path, bench_config, mock_output_handler):
        """Kill point: the process dies while unlinking symlinks, before the proxy is told. The
        marker must already be on disk, and the certificate record left untouched so a rerun
        still finds it."""
        cert = self._existing_cert()
        bench_config.ssl_certificates = [cert]
        manager, service, link_manager, _ = _manager(
            tmp_path, bench_config, mock_output_handler, certificates=[cert]
        )
        link_manager.unlink_certificate.side_effect = RuntimeError("killed mid-unlink")

        with pytest.raises(RuntimeError):
            manager.remove_certificate_by_domain(DOMAIN)

        assert bench_config.ssl_pending[DOMAIN].action == "remove"
        assert bench_config.save_count_callback.call_count == 1
        assert cert in manager.certificates

    def test_a_restart_failure_leaves_the_pending_record_visible(self, tmp_path, bench_config, mock_output_handler):
        """Kill point: files/symlinks are already gone when the proxy restart itself dies --
        exactly what can make the proxy's NEXT reload fail. The marker must survive it."""
        cert = self._existing_cert()
        bench_config.ssl_certificates = [cert]
        manager, service, link_manager, nginx_controller = _manager(
            tmp_path, bench_config, mock_output_handler, certificates=[cert]
        )
        nginx_controller.restart.side_effect = RuntimeError("killed mid-restart")

        with pytest.raises(RuntimeError):
            manager.remove_certificate_by_domain(DOMAIN)

        assert bench_config.ssl_pending[DOMAIN].action == "remove"
        assert bench_config.save_count_callback.call_count == 1

    def test_a_completed_remove_clears_pending_in_the_same_save(self, tmp_path, bench_config, mock_output_handler):
        cert = self._existing_cert()
        bench_config.ssl_certificates = [cert]
        snapshots = []
        manager, *_ = _manager(tmp_path, bench_config, mock_output_handler, certificates=[cert])
        bench_config.save_count_callback.side_effect = lambda print_message=True: snapshots.append(
            dict(bench_config.ssl_pending)
        )

        manager.remove_certificate_by_domain(DOMAIN)

        assert len(snapshots) == 2
        assert snapshots[0][DOMAIN].action == "remove"
        assert snapshots[1] == {}

    def test_the_begin_marker_save_is_quiet(self, tmp_path, bench_config, mock_output_handler):
        """P2: same reasoning as the add path's begin marker -- quiet, since the removal's own
        completion is announced separately."""
        cert = self._existing_cert()
        bench_config.ssl_certificates = [cert]
        manager, *_ = _manager(tmp_path, bench_config, mock_output_handler, certificates=[cert])

        manager.remove_certificate_by_domain(DOMAIN)

        begin_call, success_call = bench_config.save_count_callback.call_args_list
        assert begin_call == call(print_message=False)
        assert success_call == call()

    def test_remove_undoes_a_certificate_an_interrupted_add_left_live_but_unrecorded(
        self, tmp_path, bench_config, mock_output_handler
    ):
        """The matching recovery for TestAddCertificatePendingRecord's restart-failure case: no
        `[[ssl.certificates]]` entry exists (the add never got that far), but `[ssl.pending]`
        still names the domain and its type, which is what lets `fmx ssl remove` find and tear
        down the files instead of refusing outright."""
        bench_config.ssl_pending[DOMAIN] = SSLOperationRecord(
            domain=DOMAIN, action="add", ssl_type="letsencrypt", started_at="2026-01-01T00:00:00+00:00"
        )
        manager, service, link_manager, nginx_controller = _manager(
            tmp_path, bench_config, mock_output_handler, certificates=[]
        )

        manager.remove_certificate_by_domain(DOMAIN)

        link_manager.unlink_certificate.assert_called_once_with(DOMAIN, alias_domains=None)
        service.remove_certificate.assert_called_once()
        nginx_controller.restart.assert_called_once()
        assert bench_config.ssl_pending == {}

    def test_a_killed_undo_leaves_a_retryable_remove_record(self, tmp_path, bench_config, mock_output_handler):
        """P1: undoing an interrupted add records a 'remove' entry; killing THAT undo must carry
        `ssl_type` into the new record, or a retry finds no cert and no pending 'add' left to
        fall back on, raising not-found forever instead of finishing the undo."""
        bench_config.ssl_pending[DOMAIN] = SSLOperationRecord(
            domain=DOMAIN, action="add", ssl_type="letsencrypt", started_at="2026-01-01T00:00:00+00:00"
        )
        manager, service, link_manager, nginx_controller = _manager(
            tmp_path, bench_config, mock_output_handler, certificates=[]
        )
        link_manager.unlink_certificate.side_effect = RuntimeError("killed mid-undo")

        with pytest.raises(RuntimeError):
            manager.remove_certificate_by_domain(DOMAIN)

        assert bench_config.ssl_pending[DOMAIN].action == "remove"
        assert bench_config.ssl_pending[DOMAIN].ssl_type == "letsencrypt"

        # Retry after the kill: bench_config.ssl_pending is what a rerun of `fmx ssl remove`
        # actually reads, and its carried-over ssl_type is what makes this resolvable.
        link_manager.unlink_certificate.side_effect = None
        manager.remove_certificate_by_domain(DOMAIN)

        assert bench_config.ssl_pending == {}

    def test_remove_still_refuses_a_domain_with_neither_a_record_nor_a_pending_add(
        self, tmp_path, bench_config, mock_output_handler
    ):
        """Regression guard: the pending-record fallback must not turn every unknown domain into
        a silent no-op removal."""
        manager, *_ = _manager(tmp_path, bench_config, mock_output_handler, certificates=[])

        with pytest.raises(SSLCertificateNotFoundError):
            manager.remove_certificate_by_domain(DOMAIN)
