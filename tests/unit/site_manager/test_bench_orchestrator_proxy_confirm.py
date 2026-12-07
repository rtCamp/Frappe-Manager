"""`fmx create`'s last step used to report success the instant the bench's OWN containers
answered (`is_bench_created`, `verify_site_reachable_through_nginx`), without ever asking the
SHARED front proxy (`fm_nginx-proxy`) whether it had actually picked up the new site. These pin
`BenchOrchestrator.confirm_proxy_serving` (warn on a slow proxy, never fail) and where
`_phase5_finalize` calls it.
"""

from unittest.mock import MagicMock

import pytest

from frappe_manager.site_manager.modules import bench_orchestrator
from frappe_manager.site_manager.modules.bench_orchestrator import BenchOrchestrator


def _bench(*, nginx_container: str | None = "fm__x__nginx"):
    bench = MagicMock()
    bench.name = "x.localhost"
    bench.site_name = "x.localhost"
    bench.compose_file_manager.get_container_names.return_value = (
        {"nginx": nginx_container} if nginx_container else {}
    )
    return bench


def test_confirms_silently_once_the_proxy_lists_the_bench_nginx(monkeypatch):
    bench = _bench()
    monkeypatch.setattr(bench_orchestrator, "container_network_ip", lambda *a, **k: "10.1.0.9")
    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_upstream_ip", lambda *a, **k: True)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving()

    orchestrator.output.warning.assert_not_called()


def test_warns_but_does_not_raise_when_the_proxy_never_confirms(monkeypatch):
    bench = _bench()
    monkeypatch.setattr(bench_orchestrator, "container_network_ip", lambda *a, **k: "10.1.0.9")
    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_upstream_ip", lambda *a, **k: False)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving()  # must not raise

    orchestrator.output.warning.assert_called_once_with(
        "x.localhost is running, but the proxy is not serving it yet: run `fmx info x.localhost` to check"
    )


def test_the_wait_is_scoped_to_the_benchs_own_site_at_the_sixty_second_serve_deadline(monkeypatch):
    bench = _bench()
    monkeypatch.setattr(bench_orchestrator, "container_network_ip", lambda *a, **k: "10.1.0.9")
    waited = {}

    def _wait(domain, ip, present, deadline):
        waited.update(domain=domain, ip=ip, present=present, deadline=deadline)
        return True

    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_upstream_ip", _wait)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving()

    assert waited == {
        "domain": "x.localhost",
        "ip": "10.1.0.9",
        "present": True,
        "deadline": bench_orchestrator.PROXY_SERVE_CONFIRM_DEADLINE,
    }
    assert bench_orchestrator.PROXY_SERVE_CONFIRM_DEADLINE == 60.0


def test_warns_without_waiting_when_the_bench_has_no_nginx_container(monkeypatch):
    """No container to look up an IP for at all -- warn directly rather than waiting on `None`."""
    bench = _bench(nginx_container=None)
    waited = MagicMock()
    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_upstream_ip", waited)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving()

    waited.assert_not_called()
    orchestrator.output.warning.assert_called_once()


def test_phase5_skips_the_proxy_confirm_on_bench_only():
    """`--bench-only` serves nothing, so there is nothing for the shared proxy to confirm."""
    bench = MagicMock()
    bench.bench_config.runtime = "mount"
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())
    orchestrator.confirm_proxy_serving = MagicMock()

    orchestrator._phase5_finalize(bench_only=True)

    orchestrator.confirm_proxy_serving.assert_not_called()


def test_phase5_confirms_the_proxy_once_the_site_is_up():
    bench = MagicMock()
    bench.bench_config.runtime = "mount"
    bench.is_bench_created.return_value = True
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())
    orchestrator.confirm_proxy_serving = MagicMock()

    orchestrator._phase5_finalize(bench_only=False)

    orchestrator.confirm_proxy_serving.assert_called_once_with()


def test_phase5_never_confirms_the_proxy_when_the_site_itself_never_came_up():
    """A bench that fails `is_bench_created` raises before reaching the proxy confirm --
    nothing is served, so there is nothing to wait for."""
    bench = MagicMock()
    bench.bench_config.runtime = "mount"
    bench.is_bench_created.return_value = False
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())
    orchestrator.confirm_proxy_serving = MagicMock()

    with pytest.raises(Exception, match="inactive or unresponsive"):
        orchestrator._phase5_finalize(bench_only=False)

    orchestrator.confirm_proxy_serving.assert_not_called()


def test_confirms_domains_silently_once_every_domain_has_a_live_upstream_member(monkeypatch):
    """`domain add` force-recreates the bench nginx container, so this waits for an actual
    `server host:port;` line per domain rather than docker-gen's header comment alone."""
    bench = _bench()
    waited = {}

    def _wait(domains, deadline):
        waited.update(domains=domains, deadline=deadline)
        return True

    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_upstream_live", _wait)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving_domains(["www.example.com", "api.example.com"])

    assert waited == {
        "domains": ["www.example.com", "api.example.com"],
        "deadline": bench_orchestrator.PROXY_SERVE_CONFIRM_DEADLINE,
    }
    orchestrator.output.warning.assert_not_called()


def test_warns_but_does_not_raise_when_a_new_alias_never_gets_a_live_upstream_member(monkeypatch):
    """docker-gen can write the header comment before the recreated container has a network IP,
    leaving an empty upstream (every request answers 502) -- this must still warn, not pass."""
    bench = _bench()
    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_upstream_live", lambda *a, **k: False)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving_domains(["www.example.com"])  # must not raise

    orchestrator.output.warning.assert_called_once_with(
        "x.localhost is running, but the proxy is not serving it yet: run `fmx info x.localhost` to check"
    )


def test_confirms_certificate_silently_once_its_ssl_directive_is_present(monkeypatch):
    """`ssl add` places the cert on disk and HUPs docker-gen, but never changes the bench
    nginx's address either, so this checks the rendered `ssl_certificate` directive."""
    bench = _bench()
    waited = {}

    def _wait(texts, deadline):
        waited.update(texts=texts, deadline=deadline)
        return True

    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_text", _wait)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving_certificate("www.example.com")

    assert waited == {
        "texts": "ssl_certificate /etc/nginx/certs/www.example.com.crt;",
        "deadline": bench_orchestrator.PROXY_SERVE_CONFIRM_DEADLINE,
    }
    orchestrator.output.warning.assert_not_called()


def test_warns_but_does_not_raise_when_a_new_certificate_never_shows_up(monkeypatch):
    bench = _bench()
    monkeypatch.setattr(bench_orchestrator, "wait_for_proxy_text", lambda *a, **k: False)
    orchestrator = BenchOrchestrator(bench, output_handler=MagicMock())

    orchestrator.confirm_proxy_serving_certificate("www.example.com")  # must not raise

    orchestrator.output.warning.assert_called_once_with(
        "x.localhost is running, but the proxy is not serving it yet: run `fmx info x.localhost` to check"
    )
