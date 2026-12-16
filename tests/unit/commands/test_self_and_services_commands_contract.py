"""Regression contracts for `fm self *` and `fm services *`.

These commands act on SHARED infrastructure: the mariadb + nginx-proxy stack every
bench on the host depends on, plus every bench at once. The decisions defended here are the ones
whose failure mode is "every bench on this host", not "this command misbehaved":

* `fm self stop` must actually stop a bench whose containers are up, and must tear the stack down
  in dependency order (benches, then the proxy, then the database it fronts).
* `fm self upgrade` must never offer or perform a DOWNGRADE of the CLI underneath benches whose
  on-disk state was written by a newer fm.
* `fm self compose` moved to top-level `fm compose` with the canonical bench selection; it must
  still hand docker the compose files in the order fm's own DockerComposeWrapper uses, so
  `docker-compose.override.yml` still wins.
* `fm services real-ip` writes into the LIVE proxy's conf.d: the header is validated before any
  write, and a file nginx rejects is rolled back instead of being left to break the proxy's next
  start.
* `fm services info` is where the shared root-db credentials moved when they left the bench
  card, so it must actually carry them, and it must report a service whose container does not
  exist as stopped rather than omitting it.
* `fm services migrate` is the services tier of a migration (shared services + fm config):
  it stamps the system version only on success, never targets a bench, and is a no-op when
  already current. `fm migrate` refuses while this tier is behind, so this command must
  exist and work on its own.
* `fm services start|stop <service>` confirms the work it did, not only the work it skipped, and
  `fm services shell all` is refused up front instead of failing as a bogus shell exit code.

Everything external is mocked at its seam: no docker daemon, no network, no real ~/frappe.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.compose import compose
from frappe_manager.commands.self.stop import stop
from frappe_manager.commands.self.upgrade import upgrade
from frappe_manager.commands.services.info import info as services_info
from frappe_manager.commands.services.ports import ports
from frappe_manager.commands.services.restart import restart_services
from frappe_manager.commands.services.shell import shell_services
from frappe_manager.commands.services.restart import restart_services
from frappe_manager.commands.services.start import start_services
from frappe_manager.commands.services.stop import stop_services
from frappe_manager.commands.services.trusted_proxies import _fetch_cloudflare_ranges, clear, set_trusted
from frappe_manager.commands.services.trusted_proxies import status as trusted_proxies_status
from frappe_manager.docker.docker_exceptions import DockerException
from frappe_manager.docker.subprocess_output import SubprocessOutput
from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.services_manager.services import ServicesManager
from frappe_manager.site_manager.modules.realip import CLOUDFLARE_FALLBACK_RANGES, build_proxy_realip_conf, validate_cidrs

runner = CliRunner()


@pytest.fixture
def out():
    """Record what the command reported.

    tests/unit/conftest.py installs a real RichOutputHandler globally; patching the instance's
    sinks keeps `error()`'s raise-the-exception behaviour intact.
    """
    handler = get_global_output_handler()
    with (
        patch.object(handler, "print") as p,
        patch.object(handler, "warning") as w,
        patch.object(handler, "display_error") as e,
        patch.object(handler, "stop"),
        patch.object(handler, "change_head"),
    ):
        yield SimpleNamespace(print=p, warning=w, display_error=e, handler=handler)


def texts(mock) -> list[str]:
    return [c.args[0] if c.args else c.kwargs.get("text", "") for c in mock.call_args_list]


def joined(mock) -> str:
    return "\n".join(texts(mock))


def docker_failure(command: list[str], stderr: str) -> DockerException:
    return DockerException(command, SubprocessOutput(stdout=[], stderr=[stderr], combined=[stderr], exit_code=1))


# =========================================================================== #
# fm self stop
# =========================================================================== #


class StopHarness:
    """`fm self stop` over a recording services manager and bench service."""

    def __init__(self, bench_names=("vtest.localhost",), running_services=True):
        self.calls: list[str] = []
        self.services = MagicMock(name="services_manager")
        self.services.is_service_running.side_effect = lambda _s: running_services
        self.services.stop_service.side_effect = lambda services: self.calls.append(f"stop-service:{services[0]}")

        self.benches = {}
        for name in bench_names:
            bench = MagicMock(name=f"bench:{name}")
            # A PARTIALLY running bench: `bench.running` is all-or-nothing over the MAIN compose
            # file only, so a crashed frappe (or surviving worker/admin-tools containers) reads
            # as False while containers are still up.
            bench.running = False
            bench.stop.side_effect = lambda n=name: self.calls.append(f"stop-bench:{n}")
            self.benches[name] = bench

        self.bench_service = MagicMock(name="bench_service")
        self.bench_service.get_bench_names.return_value = list(bench_names)
        self.bench_service.get_bench.side_effect = lambda name, **_kw: self.benches[name]

        self.ctx = MagicMock(spec=typer.Context)
        self.ctx.obj = {"services": self.services, "verbose": False}

    def run(self, **kwargs):
        with patch("frappe_manager.commands.self.stop.BenchService", return_value=self.bench_service):
            stop(self.ctx, **{"global_only": False, "benches_only": False, **kwargs})

    def fail(self, name: str, exc: Exception):
        self.benches[name].stop.side_effect = exc


def test_a_partially_running_bench_is_still_stopped(out):
    """D57: the dropped `if bench.running` guard was strictly narrower than `bench.stop()`.

    `bench.running` never looks at docker-compose.workers.yml or docker-compose.admin-tools.yml
    and is False as soon as one main service is not 'running', while `Bench.stop()` stops all
    three. Skipping on it left running containers behind on exactly the loaded host this command
    exists to reclaim RAM on.
    """
    h = StopHarness()

    h.run(benches_only=True)

    h.benches["vtest.localhost"].stop.assert_called_once_with()
    assert "Skipping already stopped bench vtest.localhost" not in joined(out.print)
    assert "Stopped bench vtest.localhost" in joined(out.print)


def test_shutdown_runs_benches_then_the_proxy_then_the_database(out):
    """D64: dependency order. The proxy must go down before the database(s) it fronts, and both
    after the benches, so nothing is ever reachable-but-databaseless."""
    h = StopHarness()

    h.run()

    assert h.calls == [
        "stop-bench:vtest.localhost",
        "stop-service:nginx-proxy",
        "stop-service:postgres",
        "stop-service:mariadb",
    ]


def test_benches_only_never_touches_the_global_services(out):
    h = StopHarness()

    h.run(benches_only=True)

    assert h.calls == ["stop-bench:vtest.localhost"]


def test_global_only_never_touches_the_benches(out):
    h = StopHarness()

    h.run(global_only=True)

    assert h.calls == ["stop-service:nginx-proxy", "stop-service:postgres", "stop-service:mariadb"]


def test_an_already_stopped_service_is_still_skipped(out):
    h = StopHarness(running_services=False)

    h.run(global_only=True)

    assert h.calls == []


def test_a_bench_that_could_not_be_stopped_makes_the_command_exit_nonzero(out):
    """The best-effort loop is right, reporting success afterwards is not: `fm self stop` used to
    warn about the bench it failed to stop and then exit 0, so a script was told the host was
    quiet while containers were still up. The same file already exits 1 for a bad flag pair."""
    h = StopHarness(bench_names=("a.localhost", "b.localhost"))
    h.fail("a.localhost", RuntimeError("compose down failed"))

    with pytest.raises(typer.Exit) as exc:
        h.run()

    assert exc.value.exit_code == 1
    # Best effort preserved: the other bench and every global service were still stopped.
    assert h.calls == [
        "stop-bench:b.localhost",
        "stop-service:nginx-proxy",
        "stop-service:postgres",
        "stop-service:mariadb",
    ]
    assert "Failed to stop a.localhost: compose down failed" in joined(out.warning)
    assert "Still running: a.localhost" in joined(out.display_error)


def test_the_failure_report_names_every_bench_still_up(out):
    h = StopHarness(bench_names=("a.localhost", "b.localhost"))
    h.fail("a.localhost", RuntimeError("boom"))
    h.fail("b.localhost", RuntimeError("boom"))

    with pytest.raises(typer.Exit):
        h.run()

    assert "Still running: a.localhost, b.localhost" in joined(out.display_error)


def test_a_clean_shutdown_reports_nothing_still_running(out):
    h = StopHarness(bench_names=("a.localhost",))

    h.run()

    out.display_error.assert_not_called()


def test_a_bench_failure_is_reported_even_with_benches_only(out):
    """--benches-only skips the global block, so the exit must not hang off it."""
    h = StopHarness(bench_names=("a.localhost",))
    h.fail("a.localhost", RuntimeError("boom"))

    with pytest.raises(typer.Exit) as exc:
        h.run(benches_only=True)

    assert exc.value.exit_code == 1


def test_global_only_cannot_fail_on_a_bench_it_never_looked_at(out):
    h = StopHarness(bench_names=("a.localhost",))
    h.fail("a.localhost", RuntimeError("boom"))

    h.run(global_only=True)

    out.display_error.assert_not_called()


# =========================================================================== #
# fm self upgrade
# =========================================================================== #


def run_upgrade(published: str, current: str, *, yes: bool = True):
    ctx = MagicMock(spec=typer.Context)
    payload = MagicMock()
    payload.text = json.dumps({"info": {"version": published}})
    with (
        patch("requests.get", return_value=payload),
        patch("frappe_manager.commands.self.upgrade.get_current_fm_version", return_value=current),
        patch("frappe_manager.commands.self.upgrade.install_package") as install,
    ):
        upgrade(ctx, yes=yes)
    return install


def test_a_published_version_older_than_the_installed_one_is_never_installed(out):
    """D58: the test was plain string inequality, so a dev build (which is AHEAD of the published
    release) was offered the PyPI version -- and `--yes` performed that downgrade unattended."""
    install = run_upgrade(published="0.19.3", current="1.0.0.dev0")

    install.assert_not_called()
    assert "New update available" not in joined(out.print)
    assert "fmx is already up to date (v1.0.0.dev0)" in joined(out.print)


def test_an_identical_version_is_not_an_update(out):
    install = run_upgrade(published="0.19.3", current="0.19.3")

    install.assert_not_called()


def test_a_newer_published_version_is_still_installed(out):
    install = run_upgrade(published="1.0.1", current="1.0.0.dev0")

    install.assert_called_once_with("frappe-manager", "1.0.1")


# =========================================================================== #
# fm compose
# =========================================================================== #


def test_compose_files_are_ordered_base_first_and_override_last(tmp_path, out):
    """D63: glob-sorted order put docker-compose.yml LAST, so the base overrode the user's
    docker-compose.override.yml -- the inverse of DockerComposeWrapper's documented contract."""
    bench_path = tmp_path / "vtest.localhost"
    bench_path.mkdir()
    for name in (
        "docker-compose.yml",
        "docker-compose.override.yml",
        "docker-compose.workers.yml",
        "docker-compose.admin-tools.yml",
    ):
        (bench_path / name).write_text("services: {}\n")

    ctx = MagicMock(spec=typer.Context)
    ctx.args = ["ps"]

    with (
        patch("frappe_manager.commands.compose.CLI_BENCHES_DIRECTORY", tmp_path),
        patch("os.chdir"),
        patch("os.execvp") as execvp,
    ):
        compose(ctx, benchname="vtest.localhost")

    argv = execvp.call_args.args[1]
    assert argv == [
        "docker",
        "compose",
        "-f",
        "docker-compose.yml",
        "-f",
        "docker-compose.workers.yml",
        "-f",
        "docker-compose.admin-tools.yml",
        "-f",
        "docker-compose.override.yml",
        "ps",
    ]


def test_compose_double_dash_shifts_the_bound_token_into_the_args_and_picks_the_bench(
    tmp_path, out, monkeypatch
):
    """`fm compose -- ps`: click consumes the `--` and binds 'ps' to BENCH, so the command must
    read argv to tell this apart from `fm compose ps`, treat 'ps' as the first docker compose
    argument, and resolve the bench the way every bench command does when the name is omitted."""
    bench_path = tmp_path / "picked.localhost"
    bench_path.mkdir()
    (bench_path / "docker-compose.yml").write_text("services: {}\n")

    ctx = MagicMock(spec=typer.Context)
    ctx.args = ["-a"]
    monkeypatch.setattr(sys, "argv", ["fm", "compose", "--", "ps", "-a"])

    with (
        patch("frappe_manager.commands.compose.CLI_BENCHES_DIRECTORY", tmp_path),
        patch(
            "frappe_manager.commands.compose.sitename_callback", return_value="picked.localhost"
        ) as resolver,
        patch("os.chdir") as chdir,
        patch("os.execvp") as execvp,
    ):
        compose(ctx, benchname="ps")

    resolver.assert_called_once_with(ctx, None)
    chdir.assert_called_once_with(bench_path)
    assert execvp.call_args.args[1] == ["docker", "compose", "-f", "docker-compose.yml", "ps", "-a"]


def test_compose_named_bench_not_found_teaches_the_double_dash_form(tmp_path, out, monkeypatch):
    """A typo'd bench must still fail loudly -- never be silently handed to docker compose --
    and the refusal names the escape hatch."""
    from frappe_manager.commands.compose import _benchname_callback
    from frappe_manager.site_manager.exceptions import BenchNotFoundError

    monkeypatch.setattr(sys, "argv", ["fm", "compose", "ps"])

    ctx = MagicMock(spec=typer.Context)

    with (
        patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", tmp_path),
        pytest.raises(BenchNotFoundError) as excinfo,
    ):
        _benchname_callback(ctx, "ps")

    assert "fmx compose -- ps" in str(excinfo.value)


# =========================================================================== #
# fm services trusted-proxies
# =========================================================================== #

EXISTING_CONF = "# fm-real-ip\nset_real_ip_from 10.0.0.0/8;\nreal_ip_header X-Forwarded-For;\n"


class TrustedProxiesHarness:
    def __init__(self, tmp_path: Path, *, proxy_running=True, nginx_t_fails=False, reload_ok=True):
        self.confd = tmp_path / "confd"
        self.confd.mkdir(parents=True)
        self.conf = self.confd / "fm-real-ip.conf"

        self.services = MagicMock(name="services_manager")
        self.services.proxy_storage.dirs.confd.host = str(self.confd)
        self.services.is_service_running.side_effect = lambda _s: proxy_running
        if nginx_t_fails:
            self.services.docker_client.compose.exec.side_effect = docker_failure(
                ["docker", "compose", "exec", "nginx-proxy", "nginx", "-t"],
                'invalid number of arguments in "deny" directive',
            )
        self.services.nginx_controller.reload.return_value = reload_ok
        self.services.apply_forwarded_trust_env.return_value = False

        self.ctx = MagicMock(spec=typer.Context)
        self.ctx.obj = {"services": self.services}

    def run(self, **kwargs):
        set_trusted(
            self.ctx,
            **{"cdn": None, "trust": [], "local": False, "client_ip_header": None, **kwargs},
        )


def test_changing_the_trusted_set_rewrites_each_benchs_gunicorn_wrapper(tmp_path, out, monkeypatch):
    """The wrapper carries whether gunicorn believes a forwarded scheme, which is a HOST fact.
    `fm restart` only re-execs what the file already says, so the command that changes the fact
    has to write it -- otherwise a removed front leaves gunicorn trusting it forever."""
    h = TrustedProxiesHarness(tmp_path)
    benches = tmp_path / "benches"
    for name in ("alpha", "beta"):
        (benches / name).mkdir(parents=True)
        (benches / name / "bench_config.toml").write_text("")
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", benches)

    refreshed: list[str] = []

    def _bench(name, _services, **_kwargs):
        from frappe_manager.site_manager.bench_config import FMBenchEnvType

        bench = MagicMock(name=name)
        bench.path = benches / name
        bench.bench_config.environment_type = (
            FMBenchEnvType.prod if name == "alpha" else FMBenchEnvType.dev
        )
        bench.supervisor.refresh_gunicorn_wrapper.side_effect = lambda _p: refreshed.append(name) or True
        return bench

    monkeypatch.setattr("frappe_manager.site_manager.site.Bench.get_object", _bench)

    h.run(trust=["203.0.113.0/24"])

    # Both wrappers are rewritten; only the prod bench is named, because a dev bench runs
    # `bench serve` from the image's own config and never reads this file.
    assert refreshed == ["alpha", "beta"]
    printed = joined(out.print)
    assert "fmx restart alpha" in printed
    assert "beta" not in printed.split("fmx restart")[-1].split("'")[0]


def test_a_bench_that_cannot_be_loaded_does_not_fail_the_command(tmp_path, out, monkeypatch):
    """The trust is already applied at the proxy by this point; a broken bench is a separate
    problem and must not make the operator think the trust change failed."""
    h = TrustedProxiesHarness(tmp_path)
    benches = tmp_path / "benches"
    (benches / "broken").mkdir(parents=True)
    (benches / "broken" / "bench_config.toml").write_text("")
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", benches)
    monkeypatch.setattr(
        "frappe_manager.site_manager.site.Bench.get_object",
        MagicMock(side_effect=RuntimeError("bad config")),
    )

    h.run(trust=["203.0.113.0/24"])

    assert "Trusted proxies active" in joined(out.print)
    assert "broken" in joined(out.warning)


def test_trusting_a_loopback_range_is_refused_because_it_can_never_match(tmp_path, out):
    """fm's proxy is a container, and docker source-NATs a connection from this machine to the
    bridge gateway: a loopback range matches nothing. Writing it would look configured and trust
    nobody, which is worse than either trusting or not."""
    h = TrustedProxiesHarness(tmp_path)

    with pytest.raises(typer.Exit):
        h.run(trust=["127.0.0.1"])

    assert not h.conf.exists()
    assert "--local" in joined(out.display_error)


def test_local_trusts_the_address_a_same_machine_front_actually_arrives_from(tmp_path, out, monkeypatch):
    monkeypatch.setattr(
        "frappe_manager.commands.services.trusted_proxies.get_frontend_gateway",
        lambda **_: "10.1.0.1",
    )
    h = TrustedProxiesHarness(tmp_path)

    h.run(local=True)

    assert "set_real_ip_from 10.1.0.1/32;" in h.conf.read_text()


def test_local_reports_the_resolved_cidr_not_the_flag(tmp_path, out, monkeypatch):
    """--json must carry the CIDR fmx resolved and wrote, not the --local flag it was given."""
    monkeypatch.setattr(
        "frappe_manager.commands.services.trusted_proxies.get_frontend_gateway",
        lambda **_: "10.3.0.1",
    )
    h = TrustedProxiesHarness(tmp_path)

    with patch.object(out.handler, "print_data") as print_data:
        h.run(local=True, json_result=True)

    print_data.assert_called_once_with(
        {"trusted_ranges": ["10.3.0.1/32"], "client_ip_header": "X-Forwarded-For", "recursive": True}
    )


def test_cdn_cloudflare_reports_the_full_range_list_it_wrote(tmp_path, out, monkeypatch):
    """--cdn resolves to many ranges; the payload must carry what was written, not the flag."""
    ranges = ["173.245.48.0/20", "103.21.244.0/22"]
    monkeypatch.setattr(
        "frappe_manager.commands.services.trusted_proxies._fetch_cloudflare_ranges",
        lambda _output: ranges,
    )
    h = TrustedProxiesHarness(tmp_path)

    with patch.object(out.handler, "print_data") as print_data:
        h.run(cdn="cloudflare", json_result=True)

    print_data.assert_called_once_with(
        {"trusted_ranges": ranges, "client_ip_header": "CF-Connecting-IP", "recursive": True}
    )


def test_the_vendored_cloudflare_fallback_is_used_when_the_live_fetch_is_unreachable(out, monkeypatch):
    """V10: the OTHER half of `--cdn cloudflare` -- `_fetch_cloudflare_ranges` itself, not stubbed
    out the way the test above stubs it. Only the network call fails here, so this proves the
    vendored list it falls back to is both the one actually returned and real, parseable CIDRs,
    not just that the live path is skipped."""
    monkeypatch.setattr(
        "requests.get",
        MagicMock(side_effect=ConnectionError("no network in this sandbox")),
    )

    ranges = _fetch_cloudflare_ranges(out.handler)

    assert ranges == CLOUDFLARE_FALLBACK_RANGES
    assert validate_cidrs(ranges) == ranges
    assert "vendored" in joined(out.warning)




def test_a_header_that_is_not_a_token_is_rejected_before_anything_is_written(tmp_path, out):
    """D62: --client-ip-header went verbatim into `real_ip_header <value>;`, so a ';' injected
    arbitrary directives into the live proxy's conf.d."""
    h = TrustedProxiesHarness(tmp_path)

    with pytest.raises(typer.Exit):
        h.run(trust=["1.2.3.0/24"], client_ip_header="X-Real-IP; deny all; #")

    assert not h.conf.exists()
    h.services.nginx_controller.reload.assert_not_called()
    assert "is not a valid header name" in joined(out.display_error)


def test_a_config_nginx_rejects_is_rolled_back_and_the_command_fails(tmp_path, out):
    """D62: nothing ran `nginx -t`, and the file stayed behind in a directory bind-mounted into
    the global proxy -- so the proxy refused to start on its next restart, taking every bench on
    the host down long after this command reported success."""
    h = TrustedProxiesHarness(tmp_path, nginx_t_fails=True)
    h.conf.write_text(EXISTING_CONF)

    with pytest.raises(typer.Exit):
        h.run(trust=["203.0.113.0/24"])

    assert h.conf.read_text() == EXISTING_CONF
    h.services.nginx_controller.reload.assert_not_called()
    assert "rolled back" in joined(out.display_error)
    assert "Trusted proxies active" not in joined(out.print)


def test_a_rejected_first_write_leaves_no_file_behind(tmp_path, out):
    h = TrustedProxiesHarness(tmp_path, nginx_t_fails=True)

    with pytest.raises(typer.Exit):
        h.run(trust=["203.0.113.0/24"])

    assert not h.conf.exists()


def test_a_validated_config_is_written_and_the_proxy_reloaded(tmp_path, out):
    h = TrustedProxiesHarness(tmp_path)

    h.run(trust=["203.0.113.0/24"], client_ip_header="X-Forwarded-For")

    assert h.conf.read_text() == build_proxy_realip_conf(["203.0.113.0/24"], "X-Forwarded-For", recursive=True)
    h.services.docker_client.compose.exec.assert_called_once_with(
        service="nginx-proxy", command="nginx -t", stream=False
    )
    h.services.nginx_controller.reload.assert_called_once_with()
    assert "Trusted proxies active" in joined(out.print)


def test_a_failed_reload_is_not_reported_as_active(tmp_path, out):
    """D62: NginxController.reload() only warned on a persistent failure while the command printed
    'active' regardless."""
    h = TrustedProxiesHarness(tmp_path, reload_ok=False)

    h.run(trust=["203.0.113.0/24"])

    assert "Trusted proxies active" not in joined(out.print)
    assert "did not reload" in joined(out.warning)


def test_a_stopped_proxy_is_reported_as_pending_not_active(tmp_path, out):
    """D62 (smaller hole): with the proxy down there is nothing to validate against and reload()
    is a no-op, so claiming the configuration is active is false."""
    h = TrustedProxiesHarness(tmp_path, proxy_running=False)

    h.run(trust=["203.0.113.0/24"])

    assert h.conf.exists()
    h.services.docker_client.compose.exec.assert_not_called()
    assert "Trusted proxies active" not in joined(out.print)
    assert "applies on next start" in joined(out.print)


def _ports_rig(tmp_path, monkeypatch, *, ports_changed=True, stack_exists=True):
    config = SimpleNamespace(
        proxy=SimpleNamespace(http_port=80, https_port=443, bind=None),
        export_to_toml=MagicMock(),
    )
    monkeypatch.setattr(
        "frappe_manager.commands.services.ports.FMConfigManager.import_from_toml",
        classmethod(lambda cls: config),
    )
    services = MagicMock(name="services_manager")
    services.compose_path = tmp_path / "docker-compose.yml"
    if stack_exists:
        services.compose_path.write_text("services: {}\n")
    services.apply_proxy_ports.return_value = ports_changed
    ctx = MagicMock(spec=typer.Context)
    ctx.obj = {"services": services}
    return ctx, config, services


def test_a_refused_port_change_does_not_record_the_ports_it_refused(tmp_path, out, monkeypatch):
    """`prompt_ask` raises on a non-interactive host. The setting used to be written before the
    prompt, so a run that said it could not proceed had already put ports in fm_config.toml that
    the proxy is not published on."""
    ctx, config, services = _ports_rig(tmp_path, monkeypatch)
    with patch.object(out.handler, "prompt_ask", side_effect=typer.Exit(code=1)), pytest.raises(typer.Exit):
        ports(ctx, http=8080, https=8443, bind=None, yes=False)

    config.export_to_toml.assert_not_called()
    assert config.proxy.http_port == 80
    services.compose_file_manager.write_to_file.assert_not_called()


def test_declining_the_recreate_still_records_the_ports_and_says_how_to_apply(tmp_path, out, monkeypatch):
    """Declining is a decision, not a refusal: the ports are saved and applied by the named restart."""
    ctx, config, services = _ports_rig(tmp_path, monkeypatch)
    with patch.object(out.handler, "prompt_ask", return_value="no"):
        ports(ctx, http=8080, https=8443, bind=None, yes=False)

    config.export_to_toml.assert_called_once()
    assert config.proxy.http_port == 8080
    assert "restart nginx-proxy --recreate" in joined(out.print)


def test_the_ports_asked_for_are_the_ports_compared_against(tmp_path, out, monkeypatch):
    """`apply_proxy_ports` used to re-read fm_config.toml itself, so it answered about whatever was
    on disk rather than what was typed. That made the caller's write-before-call ordering
    load-bearing and invisible: moving the write later made the command report 'already published'
    about ports the proxy was not on."""
    ctx, _config, services = _ports_rig(tmp_path, monkeypatch)

    with patch.object(out.handler, "prompt_ask", return_value="no"):
        ports(ctx, http=8080, https=8443, bind=None, yes=False)

    services.apply_proxy_ports.assert_called_once_with(http=8080, https=8443, bind=None)


def test_json_result_reports_the_written_only_state_when_nothing_is_running(tmp_path, out, monkeypatch):
    """No stack yet: the setting is written and nothing is created, so `applied` must read False,
    not be guessed from the absence of a container."""
    ctx, _config, _services = _ports_rig(tmp_path, monkeypatch, stack_exists=False)
    with patch.object(out.handler, "print_data") as print_data:
        ports(ctx, http=8080, https=8443, bind=None, yes=False, json_result=True)

    print_data.assert_called_once_with({"applied": False, "http": 8080, "https": 8443, "bind": None})


def test_json_result_reports_applied_once_the_running_proxy_is_recreated(tmp_path, out, monkeypatch):
    """A running proxy actually gets recreated: `applied` must read True, the one bit an exit
    code cannot carry, and it must come from the branch that did the recreate, not re-derived."""
    ctx, _config, services = _ports_rig(tmp_path, monkeypatch, ports_changed=True)
    with patch.object(out.handler, "print_data") as print_data:
        ports(ctx, http=8080, https=8443, bind=None, yes=True, json_result=True)

    services.docker_client.compose.up.assert_called_once_with(
        services=["nginx-proxy"], detach=True, force_recreate=True, pull="never", stream=False
    )
    print_data.assert_called_once_with({"applied": True, "http": 8080, "https": 8443, "bind": None})



def test_clearing_the_trusted_set_recreates_the_proxy_when_the_env_moves(tmp_path, out):
    """TRUST_DOWNSTREAM_PROXY is an env var, fixed at container creation: a reload cannot apply it,
    so a trusted set that empties has to recreate the proxy or gunicorn keeps trusting a header
    nothing is vouching for any more."""
    h = TrustedProxiesHarness(tmp_path)
    h.conf.write_text(build_proxy_realip_conf(["203.0.113.0/24"], "X-Forwarded-For", recursive=True))
    h.services.apply_forwarded_trust_env.return_value = True

    clear(h.ctx)

    assert not h.conf.exists()
    h.services.docker_client.compose.up.assert_called_once_with(
        services=["nginx-proxy"], detach=True, force_recreate=True, pull="never", stream=False
    )


def test_clearing_when_nothing_was_trusted_touches_no_container(tmp_path, out):
    h = TrustedProxiesHarness(tmp_path)

    clear(h.ctx)

    h.services.docker_client.compose.up.assert_not_called()


def test_a_planned_set_names_the_ranges_and_writes_no_conf(tmp_path, out):
    """`--cdn cloudflare` expands to a list nobody can predict by reading the command, and what
    it writes lands in the LIVE global proxy's conf.d. The plan is where you check it first."""
    h = TrustedProxiesHarness(tmp_path)

    h.run(trust=["10.0.0.0/8"], dry_run=True)

    assert not h.conf.exists()
    assert "10.0.0.0/8" in joined(out.print)


def test_a_planned_clear_names_what_would_stop_being_trusted_and_keeps_the_conf(tmp_path, out):
    h = TrustedProxiesHarness(tmp_path)
    h.conf.write_text(build_proxy_realip_conf(["203.0.113.0/24"], "X-Forwarded-For", recursive=True))

    clear(h.ctx, dry_run=True)

    assert h.conf.exists()
    assert "203.0.113.0/24" in joined(out.print)


def test_status_json_reports_trusted_true_once_a_real_conf_is_in_force(tmp_path, out):
    h = TrustedProxiesHarness(tmp_path)
    h.conf.write_text(build_proxy_realip_conf(["203.0.113.0/24"], "X-Forwarded-For", recursive=True))

    with patch.object(out.handler, "print_data") as print_data:
        trusted_proxies_status(h.ctx, json_results=True)

    assert print_data.call_args.args[0]["trusted"] is True


def test_status_json_reports_trusted_false_with_no_conf(tmp_path, out):
    h = TrustedProxiesHarness(tmp_path)

    with patch.object(out.handler, "print_data") as print_data:
        trusted_proxies_status(h.ctx, json_results=True)

    assert print_data.call_args.args[0]["trusted"] is False


def test_the_self_call_warning_is_keyed_on_domains_not_bench_names(tmp_path, out, monkeypatch):
    """The bug: it looked for `<bench>.crt`, but certificates are filed under the DOMAIN, so a
    bench named `redir` serving a certified `redir.localhost` was reported as uncertified."""
    h = TrustedProxiesHarness(tmp_path)
    certs = tmp_path / "certs"
    certs.mkdir()
    h.services.proxy_storage.dirs.certs.host = str(certs)

    benches = tmp_path / "benches"
    (benches / "redir").mkdir(parents=True)
    (benches / "redir" / "bench_config.toml").write_text('[sites."redir.localhost"]\n')
    (benches / "bare").mkdir(parents=True)
    (benches / "bare" / "bench_config.toml").write_text('[sites."bare.localhost"]\n')
    monkeypatch.setattr("frappe_manager.CLI_BENCHES_DIRECTORY", benches)
    (certs / "redir.localhost.crt").symlink_to("/usr/share/nginx/ssl/redir.localhost.crt")

    h.run(trust=["203.0.113.0/24"])

    warning = joined(out.print).split("TLS for")[-1]
    assert "bare.localhost" in warning
    assert "redir.localhost" not in warning.split(";")[0]


# =========================================================================== #
# fm services info
# =========================================================================== #


class _CardSpy:
    """Stand-in for railcard.Card recording the facts the command decided on."""

    made: list = []

    def __init__(self, name, meta, active=True, link=None):
        self.name, self.meta, self.active, self.link = name, meta, active, link
        self.rows: list[tuple[str, str]] = []
        _CardSpy.made.append(self)

    def fact(self, label, value):
        self.rows.append((label, value))
        return self

    def section(self, title):
        return self

    def render(self):
        return f"<rendered {self.name}>"

    @property
    def facts(self) -> dict:
        return dict(self.rows)


class ServicesInfoHarness:
    def __init__(self, tmp_path: Path, *, statuses=None, postgres=None):
        self.confd = tmp_path / "confd"
        self.confd.mkdir(parents=True)

        self.services = MagicMock(name="services_manager")
        self.services.path = tmp_path / "services"
        self.services.database_manager.database_server_info = SimpleNamespace(
            user="root", password="rootpass", host="mariadb"
        )
        self.services.proxy_storage.dirs.confd.host = str(self.confd)
        declared = ["mariadb", "nginx-proxy"]
        containers = {"mariadb": "fm__mariadb", "nginx-proxy": "fm__nginx-proxy"}
        default = [
            {"Service": "mariadb", "State": "running", "Name": "fm__mariadb"},
            {"Service": "nginx-proxy", "State": "running", "Name": "fm__nginx-proxy"},
        ]
        # `postgres` here means the engine is ACTIVE (its `disabled` profile is off), not
        # necessarily running -- same way `mariadb`/`nginx-proxy` above are declared regardless
        # of the `statuses` override a caller passes for the other engine.
        if postgres is not None:
            declared.append("postgres")
            containers["postgres"] = "fm__postgres"
            default.append({"Service": "postgres", "State": "running", "Name": "fm__postgres"})
            self.services.database_server_info_for.return_value = SimpleNamespace(**postgres)
        self.services.compose_file_manager.get_services_list.return_value = declared
        self.services.compose_file_manager.get_container_names.return_value = containers
        self.services.docker_client.compose.get_all_services_status.return_value = (
            default if statuses is None else statuses
        )
        # Opt-in only: a bare MagicMock here is truthy and unpacks as `(baked, host)`, which
        # would crash `info()`'s leftovers section for every test in this class.
        self.services.proxy_docker_gid_mismatch.return_value = None

        from frappe_manager.metadata_manager import FMPruneConfig

        self.fm_config = MagicMock(name="fm_config_manager")
        self.fm_config.prune = FMPruneConfig()

        self.ctx = MagicMock(spec=typer.Context)
        self.ctx.obj = {"services": self.services, "fm_config_manager": self.fm_config}

    def run(self, monkeypatch) -> _CardSpy:
        from frappe_manager.output_manager import railcard

        _CardSpy.made = []
        monkeypatch.setattr(railcard, "Card", _CardSpy)
        services_info(self.ctx)
        (card,) = _CardSpy.made
        return card


def test_services_info_carries_the_root_db_credentials(tmp_path, out, monkeypatch):
    """The row moved off the bench card, so this card is now the ONLY place fm prints the
    shared mariadb root credentials."""
    h = ServicesInfoHarness(tmp_path)

    card = h.run(monkeypatch)

    assert card.facts["root db"] == (
        "root [fm.muted]/[/fm.muted] [fm.secret]rootpass[/fm.secret] [fm.muted]@[/fm.muted] mariadb"
    )
    assert card.active


def test_services_info_summarizes_the_trusted_proxies(tmp_path, out, monkeypatch):
    h = ServicesInfoHarness(tmp_path)
    (h.confd / "fm-real-ip.conf").write_text(
        build_proxy_realip_conf(["203.0.113.0/24", "2400:cb00::/32"], "CF-Connecting-IP", recursive=True)
    )

    card = h.run(monkeypatch)

    assert card.facts["trusted proxies"] == "trusting 2 range(s), restoring client IP from CF-Connecting-IP"


def test_services_info_never_describes_a_foreign_conf_as_fms(tmp_path, out, monkeypatch):
    """A hand-written fm-real-ip.conf (no fm marker) must read as untrusted, the same ownership
    rule every fm-managed nginx file follows."""
    h = ServicesInfoHarness(tmp_path)
    (h.confd / "fm-real-ip.conf").write_text("set_real_ip_from 10.0.0.0/8;\n")

    card = h.run(monkeypatch)

    assert "none" in card.facts["trusted proxies"]


def test_services_info_reports_the_published_ports(tmp_path, out, monkeypatch):
    """`fm services ports` has no reader of its own, so this card is where an operator finds out
    fm is not on 80/443."""
    h = ServicesInfoHarness(tmp_path)

    card = h.run(monkeypatch)

    assert "80 " in card.facts["ports"] and "443 " in card.facts["ports"]


def test_services_info_reports_a_missing_container_as_stopped(tmp_path, out, monkeypatch):
    """get_all_services_status only reports containers that exist, so a never-created service
    would otherwise silently vanish from the card."""
    h = ServicesInfoHarness(
        tmp_path, statuses=[{"Service": "mariadb", "State": "running", "Name": "fm__mariadb"}]
    )

    card = h.run(monkeypatch)

    assert "stopped:[/fm.muted] nginx-proxy" in card.facts["global"]
    assert not card.active


def test_services_info_adds_a_postgres_root_db_fact_when_the_engine_is_active(tmp_path, out, monkeypatch):
    """fm's second engine had no root endpoint on this card at all; once a site switches it on
    (the `disabled` compose profile goes off), its credentials belong here same as mariadb's."""
    h = ServicesInfoHarness(
        tmp_path, postgres={"user": "postgres", "password": "pgpass", "host": "postgres", "port": 5432}
    )

    card = h.run(monkeypatch)

    assert card.facts["root db (postgres)"] == (
        "postgres [fm.muted]/[/fm.muted] [fm.secret]pgpass[/fm.secret] [fm.muted]@[/fm.muted] postgres"
    )


def test_services_info_has_no_postgres_fact_when_the_engine_is_switched_off(tmp_path, out, monkeypatch):
    h = ServicesInfoHarness(tmp_path)

    card = h.run(monkeypatch)

    assert "root db (postgres)" not in card.facts


# =========================================================================== #
# fm services start | stop | shell
# =========================================================================== #


def make_services_ctx(running: bool, switched_off: str | None = None):
    services = MagicMock(name="services_manager")
    services.is_service_running.return_value = running
    # A bare MagicMock answers every predicate truthily, which would read as "this service is
    # switched off" and skip the work these tests are about.
    services.switched_off_reason.return_value = switched_off
    ctx = MagicMock(spec=typer.Context)
    ctx.obj = {"services": services}
    return ctx, services


def test_starting_a_stopped_service_confirms_the_work(out):
    """D65: the work path printed nothing while the no-op path printed a message, so the operator
    got confirmation only when nothing happened."""
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=False)

    start_services(ctx, ServicesEnum.mariadb)

    services.start_service.assert_called_once_with(services=["mariadb"])
    assert "Started service mariadb" in joined(out.print)


def test_stopping_a_running_service_confirms_the_work(out):
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=True)

    stop_services(ctx, ServicesEnum.mariadb)

    services.stop_service.assert_called_once_with(services=["mariadb"])
    assert "Stopped service mariadb" in joined(out.print)


def test_a_no_op_start_still_says_it_skipped(out):
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=True)

    start_services(ctx, ServicesEnum.mariadb)

    services.start_service.assert_not_called()
    assert "Skipped mariadb: already running" in joined(out.print)


def test_starting_a_switched_off_database_service_enables_and_starts_it(out):
    """An explicit `fmx services start mariadb` used to refuse with the autostart's own reason
    for never bringing it up by itself, which read as fm being broken on a host that has simply
    never needed a database yet. Naming the service explicitly now turns it on instead -- the
    same profile flip and `compose up` `reconcile_database_services` does for a newly-needed
    engine, not pinned on: the next reconcile that still finds no site using it switches it back
    off."""
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=False, switched_off="mariadb is switched off: ...")

    start_services(ctx, ServicesEnum.mariadb)

    services.start_disabled_database_service.assert_called_once_with("mariadb")
    services.start_service.assert_not_called()


def test_starting_all_leaves_a_switched_off_database_service_alone(out):
    """`fmx services start all` -- no service named -- keeps today's behaviour: it brings up only
    what sites on this host actually need. Forcing one on regardless is reserved for naming it
    explicitly, the case above."""
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=False)
    services.switched_off_reason.side_effect = lambda name: "off" if name == "postgres" else None

    start_services(ctx, ServicesEnum.all)

    services.start_disabled_database_service.assert_not_called()
    started = {c.kwargs["services"][0] for c in services.start_service.call_args_list}
    assert started == {"mariadb", "nginx-proxy"}



def test_a_service_that_never_becomes_ready_is_not_reported_as_started(out):
    """`start_service()` now blocks on database readiness (`wait_for_database_services`) before
    returning, so a database that never answers raises instead of letting this command print
    "Started service mariadb" over a crash-looping container. Uncaught here, same as every other
    `FrappeManagerException` -- fm's own handler (tests/unit/cli/test_exception_hierarchy.py) is
    what turns it into the non-zero exit."""
    from frappe_manager.services_manager import ServicesEnum
    from frappe_manager.services_manager.services_exceptions import DatabaseServiceStartTimeout

    ctx, services = make_services_ctx(running=False)
    services.start_service.side_effect = DatabaseServiceStartTimeout(150, "mariadb")

    with pytest.raises(DatabaseServiceStartTimeout):
        start_services(ctx, ServicesEnum.mariadb)

    assert "Started service mariadb" not in joined(out.print)


def test_a_service_that_never_becomes_ready_is_not_reported_as_restarted(out):
    from frappe_manager.services_manager import ServicesEnum
    from frappe_manager.services_manager.services_exceptions import DatabaseServiceStartTimeout

    ctx, services = make_services_ctx(running=False)
    services.restart_service.side_effect = DatabaseServiceStartTimeout(150, "mariadb")

    with pytest.raises(DatabaseServiceStartTimeout):
        restart_services(ctx, ServicesEnum.mariadb)

    assert "Restarted service mariadb" not in joined(out.print)



def test_services_shell_refuses_all_instead_of_running_a_bogus_exec():
    """D66: `all` is a valid ServicesEnum value but shell has no `all` branch, so it ran
    `docker compose exec all /bin/bash` and docker's "no such service: all" was swallowed and
    reported as 'Shell exited with error code: 1', as if the shell had run."""
    app = typer.Typer()
    app.command("shell")(shell_services)

    with patch("frappe_manager.services_manager.services.ServicesManager.shell") as shell:
        result = runner.invoke(app, ["all"])

    assert result.exit_code != 0
    assert "'all' is not supported" in " ".join(result.output.split())
    shell.assert_not_called()


def test_services_shell_propagates_the_containers_exit_code():
    """`fm shell` for a bench execs into the container and propagates its status. The global
    services shell printed the code and exited 0, so the two disagreed and no script could branch
    on it. Driven through the REAL ServicesManager.shell over a mocked docker client."""
    app = typer.Typer()
    app.command("shell")(shell_services)

    manager = ServicesManager(path=Path("/nonexistent"), output_handler=get_global_output_handler())
    manager.docker_client = MagicMock(name="docker_client")
    manager.docker_client.compose.exec.side_effect = DockerException(
        ["docker", "compose", "exec"],
        SubprocessOutput(stdout=[], stderr=[], combined=[], exit_code=130),
    )

    @app.callback()
    def _with_ctx(ctx: typer.Context):
        ctx.obj = {"services": manager}

    result = runner.invoke(app, ["shell", "mariadb"])

    assert result.exit_code == 130
    manager.docker_client.compose.exec.assert_called_once_with("mariadb", command="/bin/bash", capture_output=False)


def test_postgres_is_addressable_the_same_way_as_mariadb(out):
    """D-postgres: `ServicesEnum` used to omit postgres entirely, so fm's own second engine could
    not be started, stopped, restarted or shelled into even once `create --db-type postgres` had
    switched it on -- only mariadb and nginx-proxy could."""
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=False)

    start_services(ctx, ServicesEnum.postgres)

    services.start_service.assert_called_once_with(services=["postgres"])
    assert "Started service postgres" in joined(out.print)


def test_a_never_used_postgres_restart_says_so_instead_of_being_created(out):
    """The `disabled` compose profile is how fm keeps a postgres nobody uses from ever coming up;
    `restart` must refuse it with the reason rather than silently doing nothing (`compose
    restart` fails with "no such service" for a service outside the active profiles). `start`
    enables and starts it instead -- covered above."""
    from frappe_manager.services_manager import ServicesEnum

    reason = "postgres is switched off: no site on this host uses mariadb or an external database."
    ctx, services = make_services_ctx(running=False, switched_off=reason)

    restart_services(ctx, ServicesEnum.postgres)

    services.restart_service.assert_not_called()
    assert reason in joined(out.warning)


def test_services_restart_bounces_in_place_by_default(out):
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=True)

    restart_services(ctx, ServicesEnum.mariadb)

    services.restart_service.assert_called_once_with(services=["mariadb"], force_recreate=False)
    assert "Restarted service mariadb" in joined(out.print)


def test_services_restart_recreate_forwards_force_recreate(out):
    """The flag the named-flag fix (`fmx services ports`'s declined-prompt message) depends on:
    without it there was no way for `services restart` to ever recreate a container."""
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=True)

    restart_services(ctx, ServicesEnum.nginx_proxy, recreate=True)

    services.restart_service.assert_called_once_with(services=["nginx-proxy"], force_recreate=True)


def test_services_restart_all_with_recreate_forwards_it_to_every_service_but_skips_switched_off(out):
    from frappe_manager.services_manager import ServicesEnum

    ctx, services = make_services_ctx(running=True)
    services.switched_off_reason.side_effect = lambda name: "off" if name == "postgres" else None

    restart_services(ctx, ServicesEnum.all, recreate=True)

    calls = {c.kwargs["services"][0]: c.kwargs["force_recreate"] for c in services.restart_service.call_args_list}
    assert calls == {"mariadb": True, "nginx-proxy": True}
    assert "postgres" not in calls


# =========================================================================== #
# fm services migrate
# =========================================================================== #


def _run_services_migrate(*, system_version="0.19.0", current_version="1.0.0", execute_result=True, service_names=("mariadb", "nginx-proxy"), **kwargs):
    from frappe_manager.commands.services.migrate import migrate_services
    from frappe_manager.migration_manager.version import Version

    fm_config_manager = MagicMock()
    fm_config_manager.get_system_migration_version.return_value = Version(system_version)

    services_manager = MagicMock()
    services_manager.compose_file_manager.get_services_list.return_value = list(service_names)

    ctx = MagicMock(spec=typer.Context)
    ctx.obj = {"fm_config_manager": fm_config_manager, "services": services_manager}

    with (
        patch("frappe_manager.commands.services.migrate.get_current_fm_version", return_value=current_version),
        patch("frappe_manager.commands.services.migrate.MigrationExecutor") as executor_cls,
        patch("frappe_manager.commands.services.migrate.spinner"),
    ):
        executor_cls.return_value.execute.return_value = execute_result
        try:
            migrate_services(ctx, **{"yes": False, "dry_run": False, "rerun": False, **kwargs})
            raised = None
        except typer.Exit as exc:
            raised = exc
    return SimpleNamespace(executor_cls=executor_cls, fm_config_manager=fm_config_manager, services_manager=services_manager, exit=raised)


def test_services_migrate_runs_the_services_tier_only_and_never_stamps_itself(out):
    """The mocked executor is the sole stamper of the services-tier ledger (its real
    finalize_success). A stamp observed here would be the command's own duplicate write."""
    r = _run_services_migrate()

    kwargs = r.executor_cls.call_args.kwargs
    assert kwargs["migrate_global_services"] is True
    assert kwargs["target_benches"] is None
    assert r.exit is None
    r.fm_config_manager.set_system_migration_version.assert_not_called()
    r.fm_config_manager.export_to_toml.assert_not_called()


def test_services_migrate_is_a_noop_when_already_current(out):
    r = _run_services_migrate(system_version="1.0.0", current_version="1.0.0")

    assert r.exit.exit_code == 0
    r.executor_cls.assert_not_called()
    r.fm_config_manager.set_system_migration_version.assert_not_called()


def test_services_migrate_distrusts_a_ledger_that_disagrees_with_the_compose_file(out):
    """A host whose config was lost and recreated (or stamped by the old, unguarded
    `_baseline_a_new_host`) can have the ledger say current while `global-db` is still the
    compose service name. That contradiction must force a real migration rather than
    reporting up to date, because nothing else will ever re-run the rename once this exits 0."""
    r = _run_services_migrate(
        system_version="1.0.0", current_version="1.0.0", service_names=("global-db", "nginx-proxy")
    )

    assert r.exit is None
    r.executor_cls.assert_called_once()
    assert r.executor_cls.call_args.kwargs["rerun"] is True
    assert any("global-db" in t for t in texts(out.warning))


def test_a_compose_carrying_both_names_is_not_the_legacy_shape(out):
    """Both services present is a rename caught half-done, not a pre-rename install. Reading it
    as legacy would drive a fresh migration over a host that is already partway through one,
    which is the opposite of what a half-applied rename needs."""
    r = _run_services_migrate(
        system_version="1.0.0",
        current_version="1.0.0",
        service_names=("global-db", "mariadb", "nginx-proxy"),
    )

    assert r.exit.exit_code == 0
    r.executor_cls.assert_not_called()
    assert not any("global-db" in t for t in texts(out.warning))


def test_a_compose_carrying_neither_name_is_not_the_legacy_shape(out):
    """Neither name present means the file is something fmx did not write, or is unreadable in
    the way that matters here. Guessing legacy from an absence would migrate a host on no
    evidence at all; the legacy claim needs the old name actually there."""
    r = _run_services_migrate(
        system_version="1.0.0", current_version="1.0.0", service_names=("nginx-proxy",)
    )

    assert r.exit.exit_code == 0
    r.executor_cls.assert_not_called()
    assert not any("global-db" in t for t in texts(out.warning))


def test_services_migrate_stays_quiet_on_an_ordinary_upgrade_from_before_the_rename(out):
    """The boundary: on a plain 0.20.0 to 1.0.0 upgrade the compose legitimately still says
    `global-db` and the ledger is telling the truth about it, so the contradiction warning must
    not fire. Every upgrading operator sees this path, and a false alarm there says fmx found
    something wrong on a host where nothing is."""
    r = _run_services_migrate(
        system_version="0.20.0", current_version="1.0.0", service_names=("global-db", "nginx-proxy")
    )

    assert r.exit is None
    assert r.executor_cls.call_args.kwargs["rerun"] is False
    assert not any("global-db" in t for t in texts(out.warning))


def test_services_migrate_distrusts_a_prerelease_ledger_at_the_rename(out):
    """The other side of the boundary: a dev build of the release that did the rename counts as
    at-or-past it, so a ledger stamped `1.0.0.dev0` beside a `global-db` compose is the same
    contradiction as a `1.0.0` one. The dev stamp is what `_baseline_a_new_host` actually wrote."""
    r = _run_services_migrate(
        system_version="1.0.0.dev0",
        current_version="1.0.0.dev0",
        service_names=("global-db", "nginx-proxy"),
    )

    assert r.exit is None
    assert r.executor_cls.call_args.kwargs["rerun"] is True
    assert any("global-db" in t for t in texts(out.warning))


def test_services_migrate_noop_check_trusts_an_already_renamed_compose(out):
    """Control: a host actually current (mariadb present, global-db gone) still gets the
    cheap noop exit -- the compose check above must not force a migration on every run."""
    r = _run_services_migrate(system_version="1.0.0", current_version="1.0.0")

    assert r.exit.exit_code == 0
    r.executor_cls.assert_not_called()


def test_services_migrate_dry_run_on_an_up_to_date_host_reports_it_and_writes_nothing(out):
    """V9: `--dry-run` on an up-to-date host must say so in prose (the up-to-date check returns
    before `MigrationExecutor` is even built, so `dry_run` makes no difference to this branch --
    which is exactly what this pins, rather than assuming it from the code)."""
    r = _run_services_migrate(system_version="1.0.0", current_version="1.0.0", dry_run=True)

    assert r.exit.exit_code == 0
    assert any("already at v1.0.0" in t for t in texts(out.print))
    r.executor_cls.assert_not_called()
    r.fm_config_manager.set_system_migration_version.assert_not_called()
    r.fm_config_manager.export_to_toml.assert_not_called()



def test_services_migrate_rerun_runs_even_when_current(out):
    r = _run_services_migrate(system_version="1.0.0", current_version="1.0.0", rerun=True)

    assert r.exit is None
    assert r.executor_cls.call_args.kwargs["rerun"] is True


def test_services_migrate_failure_exits_without_stamping_the_version(out):
    """A failed tier migration must leave the version ledger behind, or the gate and
    fm migrate would treat a half-cut install as current."""
    r = _run_services_migrate(execute_result=False)

    assert r.exit.exit_code == 1
    r.fm_config_manager.set_system_migration_version.assert_not_called()


def test_services_migrate_hands_the_kind_scoped_backup_flags_through(out):
    """--skip-db-backup alone is the flag the motivating case needs: skip the huge engine
    dump while KEEPING the near-free config backups the rollback restores. The command's
    only job is to hand each kind through unchanged."""
    r = _run_services_migrate(skip_db_backup=True, skip_config_backup=False)

    kwargs = r.executor_cls.call_args.kwargs
    assert kwargs["skip_db_backup"] is True
    assert kwargs["skip_config_backup"] is False
    assert kwargs["skip_backup"] is False


# =========================================================================== #
# fm services prune
# =========================================================================== #


class _FakeServicesDocker:
    """Deterministic stand-in for DockerClient: no real daemon, no real subprocess. Matches
    the file's own contract (line 27: no docker daemon) now that the prune command touches it."""

    def __init__(self, running=False, compose_working_dirs=None, volumes=(), containers=()):
        self._running = running
        self._compose_working_dirs = dict(compose_working_dirs or {})
        self._volumes = list(volumes)
        self._containers = list(containers)
        self.removed_containers: list[str] = []
        self.removed_volumes: list[str] = []

    def server_running(self):
        return self._running

    def container_names(self, prefix):
        return [c for c in self._containers if c.startswith(prefix)]

    def containers_by_compose_working_dir(self, working_dirs):
        wanted = set(working_dirs)
        return sorted(n for n, wd in self._compose_working_dirs.items() if wd in wanted)

    def volume_ls(self):
        return list(self._volumes)

    def volume_rm(self, name):
        self.removed_volumes.append(name)
        return True

    def rm(self, container, force=False, volumes=False, stream=False):
        self.removed_containers.append(container)

def _run_services_prune(tmp_path, out, docker=None, **kwargs):
    """Drive the real command against a tmp host tree: [prune] defaults, no real docker daemon."""
    import os
    import time

    from frappe_manager.commands.services import prune as prune_module
    from frappe_manager.metadata_manager import FMPruneConfig

    fm_config_manager = MagicMock()
    fm_config_manager.prune = FMPruneConfig()
    ctx = MagicMock(spec=typer.Context)
    ctx.obj = {"fm_config_manager": fm_config_manager}

    backups = tmp_path / "backups"
    services = tmp_path / "services"
    now = time.time()
    sessions = backups / "migrations"
    sessions.mkdir(parents=True)
    for i in range(5):
        d = sessions / f"s{i}"
        d.mkdir()
        (d / "cfg.toml").write_bytes(b"x" * 100)
        os.utime(d, (now - (5 - i) * 60, now - (5 - i) * 60))
    for i in range(4):
        d = backups / f"services_2026-0{i + 1}-01_00-00-00"
        d.mkdir()
        os.utime(d, (now - (4 - i) * 60, now - (4 - i) * 60))
    logs = services / "mariadb" / "logs"
    logs.mkdir(parents=True)
    (logs / "error.log").write_bytes(b"e" * 2048)

    docker = docker if docker is not None else _FakeServicesDocker(running=False)
    with (
        patch.object(prune_module, "CLI_DIR", tmp_path),
        patch.object(prune_module, "CLI_SERVICES_DIRECTORY", services),
        patch.object(prune_module, "DockerClient", return_value=docker),
    ):
        try:
            prune_module.prune_services(ctx, **kwargs)
            raised = None
        except typer.Exit as exc:
            raised = exc
    return SimpleNamespace(
        exit=raised, backups=backups, sessions=sessions, logs=logs, output=out, services=services, docker=docker
    )


def test_services_prune_trims_sessions_and_legacy_dirs_and_rotates_logs(tmp_path, out):
    r = _run_services_prune(tmp_path, out, rotate_over="1K", yes=True)

    assert r.exit is None
    assert sorted(p.name for p in r.sessions.iterdir()) == ["s2", "s3", "s4"]  # newest 3 kept
    legacy = sorted(p.name for p in r.backups.iterdir() if p.name.startswith("services_"))
    assert len(legacy) == 3  # oldest wholesale services backup gone
    error_log = r.logs / "error.log"
    assert error_log.stat().st_size == 0  # truncated in place
    assert len(list(r.logs.glob("error.log.*.gz"))) == 1
    prints = " ".join(c.args[0] for c in out.print.call_args_list if c.args)
    assert "would remove" in prints and "would rotate" in prints and "Done" in prints and "reclaimed" in prints
    # Every touched path is named, one row each.
    assert str(r.sessions / "s0") in prints
    assert str(r.sessions / "s1") in prints
    assert str(r.backups / "services_2026-01-01_00-00-00") in prints
    assert str(error_log) in prints


def test_services_prune_dry_run_reports_and_touches_nothing(tmp_path, out):
    r = _run_services_prune(tmp_path, out, rotate_over="1K", dry_run=True)

    assert r.exit is None
    assert len(list(r.sessions.iterdir())) == 5
    assert (r.logs / "error.log").stat().st_size == 2048
    assert not list(r.logs.glob("*.gz"))
    prints = " ".join(c.args[0] for c in out.print.call_args_list if c.args)
    assert "would remove" in prints and "would rotate" in prints
    # Dry run names the same paths it would touch.
    assert str(r.sessions / "s0") in prints
    assert str(r.logs / "error.log") in prints


def test_services_prune_only_logs_leaves_backups_alone(tmp_path, out):
    r = _run_services_prune(tmp_path, out, rotate_over="1K", only="logs", yes=True)

    assert len(list(r.sessions.iterdir())) == 5
    assert (r.logs / "error.log").stat().st_size == 0


def test_services_prune_dry_run_names_a_leaked_container_before_sweeping_it(tmp_path, out):
    name = "services-mariadb-run-9"
    docker = _FakeServicesDocker(running=True, compose_working_dirs={name: str(tmp_path / "services")})

    r = _run_services_prune(tmp_path, out, docker=docker, only="containers", dry_run=True)

    assert r.exit is None
    prints = " ".join(str(c.args[0]) for c in r.output.print.call_args_list)
    assert f"rm          {name}" in prints
    assert docker.removed_containers == []  # dry run: named, not touched


def test_services_prune_real_run_removes_exactly_the_leaked_container(tmp_path, out):
    name = "services-mariadb-run-9"
    docker = _FakeServicesDocker(running=True, compose_working_dirs={name: str(tmp_path / "services")})

    r = _run_services_prune(tmp_path, out, docker=docker, only="containers", yes=True)

    assert r.exit is None
    assert docker.removed_containers == [name]


def test_services_prune_leaves_an_unrelated_container_alone(tmp_path, out):
    docker = _FakeServicesDocker(running=True, compose_working_dirs={"other-app-run-1": "/srv/unrelated"})

    r = _run_services_prune(tmp_path, out, docker=docker, only="containers", yes=True)

    assert r.exit is None
    assert docker.removed_containers == []


def test_services_prune_dry_run_names_a_rollback_volume_before_sweeping_it(tmp_path, out):
    volume = "fm-mariadb-data-pre-upgrade-04-Dec-26--12-00-00"
    docker = _FakeServicesDocker(running=True, volumes=["fm-mariadb-data", volume])

    r = _run_services_prune(tmp_path, out, docker=docker, only="backups", dry_run=True)

    assert r.exit is None
    prints = " ".join(str(c.args[0]) for c in r.output.print.call_args_list)
    assert f"volume rm   {volume}" in prints
    assert docker.removed_volumes == []


def test_services_prune_real_run_sweeps_a_rollback_volume_with_no_live_marker(tmp_path, out):
    volume = "fm-mariadb-data-pre-upgrade-04-Dec-26--12-00-00"
    docker = _FakeServicesDocker(running=True, volumes=["fm-mariadb-data", volume])

    r = _run_services_prune(tmp_path, out, docker=docker, only="backups", yes=True)

    assert r.exit is None
    assert docker.removed_volumes == [volume]


def test_services_prune_protects_a_volume_a_live_rollback_marker_points_at(tmp_path, out):
    from frappe_manager.utils.datadir_park import write_marker

    services_dir = tmp_path / "services"
    services_dir.mkdir(parents=True)
    volume = "fm-mariadb-data-upgraded-04-Dec-26--12-00-00"
    write_marker(services_dir, engine="mariadb", parked_to=Path(volume))
    docker = _FakeServicesDocker(running=True, volumes=["fm-mariadb-data", volume])

    r = _run_services_prune(tmp_path, out, docker=docker, only="backups", yes=True)

    assert r.exit is None
    assert docker.removed_volumes == []
    prints = " ".join(str(c.args[0]) for c in r.output.print.call_args_list)
    assert f"Kept        {volume}" in prints


def test_services_prune_protects_a_backup_session_a_live_rollback_marker_points_into(tmp_path, out):
    from frappe_manager.utils.datadir_park import write_marker

    services_dir = tmp_path / "services"
    services_dir.mkdir(parents=True)
    sessions = tmp_path / "backups" / "migrations"
    write_marker(services_dir, engine="mariadb", parked_to=sessions / "s0" / "mariadb-datadir-upgraded")

    r = _run_services_prune(tmp_path, out, only="backups", yes=True)

    assert r.exit is None
    assert (r.sessions / "s0").exists()  # the one a live marker still needs survives the sweep
    assert sorted(p.name for p in r.sessions.iterdir()) == ["s0", "s2", "s3", "s4"]
    prints = " ".join(str(c.args[0]) for c in r.output.print.call_args_list)
    assert "Kept        " in prints and "s0" in prints


def test_services_prune_rejects_a_category_that_belongs_to_the_bench_tier():
    """`releases` is a bench-tier category: the host tier has no releases to sweep.

    Declared as a closed set on the parameter, so the refusal lands at parse rather than after
    the host checks have run, and names what IS allowed.
    """
    from typer.testing import CliRunner

    from frappe_manager.commands import app

    result = CliRunner().invoke(app, ["services", "prune", "--only", "releases"])

    assert result.exit_code == 2
    assert "backups" in result.output and "containers" in result.output


def test_services_info_disk_row_reads_within_retention_when_clean(tmp_path, out, monkeypatch):
    """The clean wording is FULL (what was counted, against which threshold), so the row
    reads as a performed check rather than a skipped one."""
    h = ServicesInfoHarness(tmp_path)

    card = h.run(monkeypatch)

    assert card.facts["status"] == "[fm.muted]within retention (0 backup session(s) kept, logs under 10.0 MB)[/fm.muted]"


def test_services_info_disk_row_points_at_prune_when_beyond_retention(tmp_path, out, monkeypatch):
    import os
    import time

    from frappe_manager.migration_manager import backup_manager

    h = ServicesInfoHarness(tmp_path)
    sessions = backup_manager.CLI_MIGARATIONS_DIR / "migrations"
    sessions.mkdir(parents=True)
    now = time.time()
    for i in range(5):
        d = sessions / f"s{i}"
        d.mkdir()
        (d / "cfg").write_bytes(b"x" * 512)
        os.utime(d, (now - (5 - i) * 60, now - (5 - i) * 60))
    logs = h.services.path / "nginx-proxy" / "logs"
    logs.mkdir(parents=True)
    (logs / "access.log").write_bytes(b"a" * (11 * 1024 * 1024))

    card = h.run(monkeypatch)

    status = card.facts["status"]
    assert "2 backup session(s) beyond keep 3" in status
    assert "1 log(s) over 10.0 MB" in status
    assert "[fm.info]fmx services prune[/fm.info]" in status
    # A status row never mutates: everything is still there.
    assert len(list(sessions.iterdir())) == 5
    assert (logs / "access.log").stat().st_size == 11 * 1024 * 1024
