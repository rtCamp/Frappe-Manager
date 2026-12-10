import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import typer

from frappe_manager import CLI_BENCHES_DIRECTORY, SSL_RENEW_BEFORE_DAYS
from frappe_manager.logger import get_logger, set_context
from frappe_manager.output_manager import railcard, spinner
from frappe_manager.output_manager.silent_output import SilentOutputHandler
from frappe_manager.services_manager.proxy_dropins import ProxyDropins
from frappe_manager.site_manager.bench_service import BenchService
from frappe_manager.site_manager.modules.public_scheme import host_proxy_state, public_url
from frappe_manager.site_manager.site import Bench
from frappe_manager.ssl_manager import LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.certificate import CustomCertificate, SSLCertificate
from frappe_manager.ssl_manager.certificate_exceptions import (
    SSLCertificateManualRenewalRequired,
    SSLCertificateNotDueForRenewalError,
    SSLDNSProviderNotConfigured,
)
from frappe_manager.ssl_manager.certificate_link_manager import CertificateLinkManager
from frappe_manager.ssl_manager.external_domain_manager import ExternalDomainConfig, ExternalDomainConfigManager
from frappe_manager.ssl_manager.letsencrypt_certificate import build_letsencrypt_certificate
from frappe_manager.ssl_manager.proxy_conf import acme_webroot_conf
from frappe_manager.ssl_manager.service_factory import create_certificate_service
from frappe_manager.ssl_manager.ssl_certificate_manager import SSLCertificateManager
from frappe_manager.ssl_manager.ssl_utils import resolve_dns_provider
from frappe_manager.ssl_manager.standalone_nginx_config_manager import StandaloneNginxConfigManager
from frappe_manager.ssl_manager.storage_config import SSLStorageConfig
from frappe_manager.utils.helpers import get_certificate_expiry_date

from .helpers import cert_expiry_words, cert_status_word, get_output_handler

logger = get_logger(component="ssl_external")


def _build_certificate_storage(services_manager) -> tuple[SSLStorageConfig, CertificateLinkManager]:
    """Describe the global nginx-proxy SSL layout and the link manager that maintains it.

    Every external-domain entrypoint (add / remove / renew / list) needs exactly this pair.
    """
    dirs = services_manager.proxy_storage.dirs
    storage_config = SSLStorageConfig(
        ssl_dir=dirs.ssl.host,
        ssl_dir_container=dirs.ssl.container,
        certs_dir=dirs.certs.host,
        certs_dir_container=dirs.certs.container,
        vhostd_dir=dirs.vhostd.host,
        webroot_dir=dirs.html.host,  # For HTTP-01 challenge
    )
    return storage_config, CertificateLinkManager(storage_config)


def _build_standalone_nginx(services_manager) -> StandaloneNginxConfigManager:
    """Writer for standalone (non-bench) vhosts: only add and remove touch those configs."""
    dirs = services_manager.proxy_storage.dirs
    return StandaloneNginxConfigManager(
        conf_dir=dirs.confd.host,
        webroot_dir_container=dirs.html.container,
        certs_dir_container=dirs.certs.container,
    )


def _refuse_if_already_served(services_manager, domain: str, output) -> None:
    """Refuse a standalone certificate for a hostname something else already serves.

    A standalone vhost is a PLACEHOLDER for a domain with no backend, and it is written into the
    shared conf.d the moment `add` starts. Pointed at a bench's domain it is a second server block
    for that name, so the bench starts answering 503 before the certificate is even issued -- a
    typo in the address took a live site down. The registry check above only knows domains that
    already have a standalone certificate, which this one by definition does not.
    """
    bench_service = BenchService(CLI_BENCHES_DIRECTORY, services_manager)
    for bench_name in bench_service.get_bench_names():
        try:
            bench = Bench.get_object(bench_name, services_manager, output_handler=SilentOutputHandler())
        except Exception as e:
            logger.debug(f"standalone guard skipped {bench_name}: {e}")
            continue
        if domain in bench.bench_config.domains:
            output.display_error(
                f"'{domain}' is served by bench '{bench_name}', so it is not an external domain. "
                f"--standalone is for domains with no bench behind them; issue this one against the bench "
                f"with 'fmx ssl add {bench_name}/{domain}'."
            )
            raise typer.Exit(1)

    if domain in _get_non_bench_domains_from_nginx(services_manager):
        output.display_error(
            f"'{domain}' already has a backend in the proxy (a container publishing VIRTUAL_HOST={domain}), "
            f"so it needs no standalone placeholder: adding one would answer 503 in front of that container. "
            f"Point 'fmx ssl add --standalone' at a domain with no backend yet."
        )
        raise typer.Exit(1)


def _build_certificate_manager(
    certificates,
    storage_config: SSLStorageConfig,
    link_manager: CertificateLinkManager,
    nginx_controller,
    output,
) -> SSLCertificateManager:
    """Certificate manager for an external domain.

    `certificates` is the only thing that varies: add starts empty and hands the cert to
    add_certificate() afterwards, while remove and renew seed the manager with it.
    `config_save_callback` is always None -- there is no bench config to write back to.
    """

    def certificate_service_factory(cert, storage_cfg, output_handler):
        return create_certificate_service(cert, storage_cfg, output_handler)

    return SSLCertificateManager(
        certificates=certificates,
        service_factory=certificate_service_factory,
        link_manager=link_manager,
        nginx_controller=nginx_controller,
        storage_config=storage_config,
        output_handler=output,
        config_save_callback=None,
    )


def _add_external_certificate(
    ctx: typer.Context,
    domain: str,
    challenge: LETSENCRYPT_PREFERRED_CHALLENGE,
    cname: str | None,
    test_ca: bool,
    skip_dns_check: bool = False,
    wait_for_dns: bool = False,
    dev: bool = False,
    dns_provider: str | None = None,
    custom: bool = False,
    cert_path: Path | None = None,
    key_path: Path | None = None,
):
    """Add an SSL certificate for an external (non-bench) domain.

    Three issuers, one flow: Let's Encrypt (with optional --cname delegation and a
    --dns-provider credential label resolved at GLOBAL scope, there being no bench),
    fmx's local dev CA (--dev) and an operator-supplied import (--custom). The nginx
    sequence is identical for all three -- http vhost, certificate, https vhost -- and
    only the Let's Encrypt path runs DNS pre-checks, the others having no challenge.
    """

    services_manager = ctx.obj["services"]
    set_context(operation="ssl-add-external")
    output = get_output_handler(ctx)

    external_config_path = services_manager.path / "nginx-proxy" / "external_domains.toml"
    external_manager = ExternalDomainConfigManager(external_config_path)

    if external_manager.domain_exists(domain):
        output.display_error(f"Certificate already exists for external domain '{domain}'")
        output.print("To update certificate:", emoji_code="")
        output.print(f"  1. Remove existing: fmx ssl remove --standalone {domain}", emoji_code="")
        output.print(f"  2. Add new: fmx ssl add --standalone {domain}", emoji_code="")
        raise typer.Exit(1)

    _refuse_if_already_served(services_manager, domain, output)

    if cname and challenge != LETSENCRYPT_PREFERRED_CHALLENGE.dns01:
        output.display_error("CNAME delegation (--cname) requires DNS-01 challenge")
        output.data_raw(ctx.get_help())
        raise typer.Exit(2)

    if dns_provider and challenge != LETSENCRYPT_PREFERRED_CHALLENGE.dns01:
        output.display_error("A DNS credential label (--dns-provider) can only be used with DNS-01 challenge")
        raise typer.Exit(2)

    output.change_head(f"Adding SSL certificate for {domain} (standalone mode)")

    try:
        if dev:
            cert = SSLCertificate(domain=domain, ssl_type=SUPPORTED_SSL_TYPES.dev)
        elif custom:
            cert = CustomCertificate(
                domain=domain,
                ssl_type=SUPPORTED_SSL_TYPES.custom,
                cert_source=cert_path,
                key_source=key_path,
            )
        else:
            cert = build_letsencrypt_certificate(domain, challenge, cname, dns_provider=dns_provider)

        if dns_provider:
            # Resolve now: at issuance a mistyped label aborts the run after nginx work,
            # whereas here the user is still sitting in front of the command. bench_config
            # None: only the global [ssl.dns_providers] labels exist for an external domain.
            try:
                resolve_dns_provider(cert, None)
            except SSLDNSProviderNotConfigured as e:
                output.display_error(str(e))
                raise typer.Exit(2) from None
            output.info(f"Using DNS credentials '{dns_provider}'", emoji_code=":information:")

        if cname and not (dev or custom):
            output.info(f"Using CNAME delegation: {cname}", emoji_code=":information:")

            if not skip_dns_check:
                from frappe_manager.ssl_manager.dns_validator import DNSValidator

                output.change_head(f"Validating DNS configuration for {domain}")
                validator = DNSValidator(output_handler=output)

                if wait_for_dns:
                    propagation = validator.wait_for_cname_propagation(
                        domain=domain,
                        challenge_alias=cname,
                        timeout=300,  # 5 minutes
                        check_interval=30,  # 30 seconds
                    )

                    if not propagation.propagated:
                        output.display_error("DNS propagation timeout")
                        output.print("", emoji_code="")
                        output.print("CNAME record did not propagate within 5 minutes.", emoji_code="")
                        output.print("Expected CNAME:", emoji_code="")
                        output.print(f"  _acme-challenge.{domain}  →  _acme-challenge.{cname}", emoji_code="")
                        output.print("", emoji_code="")
                        output.print("Please verify your DNS configuration and try again.", emoji_code="")
                        raise typer.Exit(1)

                    output.print(f"{propagation.message}", emoji_code=":white_check_mark:")
                else:
                    validation = validator.validate_cname_for_acme(domain, cname)

                    if not validation.valid:
                        output.display_error("DNS validation failed")
                        output.print("", emoji_code="")
                        output.print(f"Domain: {domain}", emoji_code="")
                        output.print("Expected CNAME:", emoji_code="")
                        output.print(f"  _acme-challenge.{domain}  →  _acme-challenge.{cname}", emoji_code="")

                        if validation.actual_value:
                            output.print("", emoji_code="")
                            output.print("Current CNAME:", emoji_code="")
                            output.print(f"  _acme-challenge.{domain}  →  {validation.actual_value}", emoji_code="")
                            output.print("", emoji_code="")
                            output.print("The CNAME record exists but points to the wrong target.", emoji_code="")
                        else:
                            output.print("", emoji_code="")
                            output.print("CNAME record not found.", emoji_code="")

                        output.print("", emoji_code="")
                        output.print("Please update your DNS to match the expected value above.", emoji_code="")
                        output.print("DNS changes may take up to 5 minutes to propagate.", emoji_code="")
                        output.print("", emoji_code="")
                        output.print("To skip this check, use: --skip-dns-check", emoji_code="")
                        output.print("To wait for propagation, use: --wait-for-dns", emoji_code="")
                        raise typer.Exit(1)

                    output.info("CNAME record verified", emoji_code=":white_check_mark:")
        elif not (dev or custom) and not skip_dns_check and challenge == LETSENCRYPT_PREFERRED_CHALLENGE.http01:
            from frappe_manager.ssl_manager.dns_validator import DNSValidator

            output.change_head(f"Checking DNS configuration for {domain}")
            validator = DNSValidator(output_handler=output)
            validation = validator.validate_a_record(domain)

            if validation.valid:
                output.info(f"Domain resolves to {validation.actual_value}", emoji_code=":white_check_mark:")
            else:
                output.warning(f"Domain {domain} doesn't have an A record")
                output.print("HTTP-01 challenge may fail if DNS is not configured correctly.", emoji_code="")
                output.print(f"Make sure {domain} points to this server's IP address.", emoji_code="")

        storage_config, link_manager = _build_certificate_storage(services_manager)
        nginx_controller = services_manager.nginx_controller
        standalone_nginx = _build_standalone_nginx(services_manager)

        output.change_head(f"Setting up nginx configuration for {domain}")
        standalone_nginx.create_http_config(domain)

        output.change_head("Reloading nginx to apply configuration")
        nginx_controller.reload()

        # Empty cert list: this cert is registered via add_certificate() below.
        cert_manager = _build_certificate_manager([], storage_config, link_manager, nginx_controller, output)

        try:
            with spinner(output, f"Generating SSL certificate for {domain}"):
                cert_manager.add_certificate(cert, test_ca=test_ca)
        except Exception as cert_error:
            output.change_head("Cleaning up after certificate generation failure")
            try:
                standalone_nginx.remove_config(domain)
                nginx_controller.reload()
                output.effect("Cleaned up nginx configuration", emoji_code=":white_check_mark:")
            except Exception as cleanup_error:
                output.warning(
                    f"Failed to remove leftover nginx config at {standalone_nginx.config_path(domain)}: "
                    f"{cleanup_error}. A vhost with no certificate can break proxy reloads and bench "
                    f"startup; run 'fmx ssl remove --standalone {domain}' to clear it"
                )
            raise cert_error

        # Steps 4 and 5 mutate the SHARED nginx-proxy conf.d, so they are test-CA-rehearsal guarded the
        # same way the persistence step below is: a test-CA rehearsal deliberately never issues (or links)
        # a certificate, and an HTTPS vhost pointing at absent cert files is a fatal nginx config
        # error that breaks reloads and startup for every bench the global proxy fronts.
        if not test_ca:
            output.change_head(f"Enabling HTTPS for {domain}")
            try:
                standalone_nginx.create_https_config(domain)

                # http01 renewals must outlive the moment the external project starts serving:
                # docker-gen's block then proxies every path to the backend, so the challenge
                # location rides vhost.d into that block too (see acme_webroot_conf). Standalone
                # only, and only for the challenge that fetches over http.
                if not (dev or custom) and challenge == LETSENCRYPT_PREFERRED_CHALLENGE.http01:
                    dropins = ProxyDropins.for_services_path(services_manager.path)
                    dropins.set(domain, "acme-challenge", acme_webroot_conf(standalone_nginx.webroot_dir))

                nginx_controller.reload()
            except Exception as post_cert_error:
                # HTTPS config or reload failed -- cert was already issued; clean up to avoid orphan
                output.change_head("Cleaning up after HTTPS configuration failure")
                # Certificate removal must not be able to block the nginx cleanup: the cert is
                # only registered on the real-CA path, so on a test-CA rehearsal this raises
                # SSLCertificateNotFoundError and the orphaned vhost this handler exists to
                # delete would survive.
                try:
                    cert_manager.remove_certificate_by_domain(domain)
                except Exception as cert_cleanup_error:
                    output.warning(
                        f"Failed to remove leftover certificate for {domain} from {storage_config.certs_dir}: "
                        f"{cert_cleanup_error}. Run 'fmx ssl remove --standalone {domain}' to clear it"
                    )
                try:
                    ProxyDropins.for_services_path(services_manager.path).remove(domain, "acme-challenge")
                    standalone_nginx.remove_config(domain)
                    nginx_controller.reload()
                    output.effect("Cleaned up nginx configuration and certificate", emoji_code=":white_check_mark:")
                except Exception as cleanup_error:
                    output.warning(
                        f"Failed to remove leftover nginx config at {standalone_nginx.config_path(domain)}: "
                        f"{cleanup_error}. A vhost with no certificate can break proxy reloads and bench "
                        f"startup; run 'fmx ssl remove --standalone {domain}' to clear it"
                    )
                raise post_cert_error
        else:
            # A test-CA rehearsal persists nothing, so the temporary ACME-challenge vhost from step 1 must
            # go as well: left behind it is an invisible standalone vhost that neither
            # `fm ssl remove --standalone` nor `fm ssl list --standalone` can reach, because
            # the domain was never written to external_domains.toml.
            output.change_head("Cleaning up rehearsal nginx configuration")
            standalone_nginx.remove_config(domain)
            nginx_controller.reload()
            output.effect("Removed temporary nginx configuration (test-CA rehearsal)", emoji_code=":white_check_mark:")

        if not test_ca:
            ssl_type = "dev" if dev else "custom" if custom else "letsencrypt"
            external_manager.add_domain(
                ExternalDomainConfig(
                    domain=domain,
                    ssl_type=ssl_type,
                    # No email: Let's Encrypt discontinued account notifications (June 2025).
                    added_at=datetime.now().isoformat(),
                    # Only Let's Encrypt has an ACME challenge; dev and custom record none.
                    challenge_type=challenge.lower() if ssl_type == "letsencrypt" else None,
                    delegation_cname=cname,
                    dns_provider=dns_provider,
                    acme_client="acme.sh",
                ),
            )

            output.effect(f"SSL certificate added for {domain}", emoji_code=":white_check_mark:")
            output.print("", emoji_code="")
            output.print("[fm.accent]To use this certificate in your Docker project:[/fm.accent]", emoji_code="")
            output.print("", emoji_code="")
            output.print("1. Add to your docker-compose.yml:", emoji_code="")
            output.print("", emoji_code="")
            output.print("   services:", emoji_code="")
            output.print("     your-app:", emoji_code="")
            output.print("       environment:", emoji_code="")
            output.print(f"         VIRTUAL_HOST: {domain}", emoji_code="")
            output.print("         VIRTUAL_PORT: 80  # Your app's port", emoji_code="")
            output.print("       networks:", emoji_code="")
            output.print("         - fm-frontend-network", emoji_code="")
            output.print("", emoji_code="")
            output.print("   networks:", emoji_code="")
            output.print("     fm-frontend-network:", emoji_code="")
            output.print("       external: true", emoji_code="")
            output.print("", emoji_code="")
            output.print("2. Start your project:", emoji_code="")
            output.print("   docker compose up -d", emoji_code="")
            output.print("", emoji_code="")
            _, _http_port, https_port = host_proxy_state()
            output.print(f"3. Access your app at: {public_url(domain, 'https', https_port=https_port)}", emoji_code="")

    # A refusal raised above (DNS validation, a label no scope configures) already reported
    # itself and chose its exit code; click's Exit subclasses Exception, so without this the
    # generic handler below would re-wrap it as "Failed to add" and flatten the code to 1.
    except typer.Exit:
        raise
    except ValueError as e:
        output.display_error(f"Failed to add certificate for {domain}: {e}")
        raise typer.Exit(1)
    except Exception as e:
        output.display_error(
            f"Failed to add certificate for {domain}: {e}. If this left an nginx configuration "
            f"behind, 'fmx ssl remove --standalone {domain}' cleans it up."
        )
        raise typer.Exit(1)


def _remove_external_certificate(ctx: typer.Context, domain: str, yes: bool):
    services_manager = ctx.obj["services"]
    set_context(operation="ssl-remove-external")
    output = get_output_handler(ctx)

    external_config_path = services_manager.path / "nginx-proxy" / "external_domains.toml"
    external_manager = ExternalDomainConfigManager(external_config_path)

    if not external_manager.domain_exists(domain):
        # `add` writes the vhost before it registers the domain, so an interrupted run (Ctrl-C,
        # crash, a failed rehearsal) leaves a marked config serving 503 for a real hostname with
        # no registry entry to find it by. Removal keyed on the registry could not see it, which
        # left `rm` by hand as the only cure. Keyed on the marker, fm can clean up after itself.
        orphan = _build_standalone_nginx(services_manager)
        if orphan.config_state(domain) is not None:
            output.warning(
                f"'{domain}' has an fmx nginx configuration but no certificate recorded: "
                f"left behind by an interrupted 'fmx ssl add --standalone'."
            )
            if not yes:
                choice = output.prompt_ask(
                    prompt=f"Remove the leftover nginx configuration for {domain}?",
                    choices=["yes", "no"],
                    default="no",
                    required_flag="--yes or -y",
                )
                if choice != "yes":
                    output.print("Cancelled.", emoji_code=":x:")
                    raise typer.Exit(1)
            ProxyDropins.for_services_path(services_manager.path).remove(domain, "acme-challenge")
            orphan.remove_config(domain)
            services_manager.nginx_controller.reload()
            output.effect(f"Removed leftover nginx configuration for {domain}", emoji_code=":white_check_mark:")
            return

        output.display_error(f"Certificate does not exist for external domain '{domain}'")
        raise typer.Exit(2)

    domain_config = external_manager.get_domain(domain)
    output.change_head(f"Removing SSL certificate for {domain}")

    if not yes:
        choice = output.prompt_ask(
            prompt=f"Remove SSL certificate for {domain}?",
            choices=["yes", "no"],
            default="no",
            required_flag="--yes or -y",
        )
        if choice != "yes":
            output.print("Cancelled.", emoji_code=":x:")
            raise typer.Exit(1)

    output.change_head(f"Removing SSL certificate for {domain}")

    try:
        cert_config = external_manager.get_domain(domain)
        if not cert_config:
            raise ValueError(f"Domain config not found for {domain}")

        cert = external_manager.to_ssl_certificate(domain)
        if not cert:
            raise ValueError(f"Could not create certificate object for {domain}")

        storage_config, link_manager = _build_certificate_storage(services_manager)
        nginx_controller = services_manager.nginx_controller
        standalone_nginx = _build_standalone_nginx(services_manager)

        cert_manager = _build_certificate_manager([cert], storage_config, link_manager, nginx_controller, output)

        # Removes symlinks, vhost.d entry, and cert files.
        with spinner(output, f"Removing SSL certificate for {domain}"):
            cert_manager.remove_certificate_by_domain(domain)

        output.change_head(f"Removing nginx configuration for {domain}")
        # The challenge fragment is standalone-add's own write; the certificate manager only
        # removes the concerns it owns.
        ProxyDropins.for_services_path(services_manager.path).remove(domain, "acme-challenge")
        standalone_nginx.remove_config(domain)
        output.info("Removed nginx configuration", emoji_code=":white_check_mark:")

        nginx_controller.reload()

        external_manager.remove_domain(domain)

        output.effect(f"SSL certificate removed for {domain}", emoji_code=":white_check_mark:")

    except Exception as e:
        output.display_error(
            f"Failed to remove certificate for {domain}: {e}. Re-running "
            f"'fmx ssl remove --standalone {domain}' finds and cleans up anything left behind."
        )
        raise typer.Exit(1)


def proxy_backend_domains(services_manager) -> set[str]:
    """Every hostname a container is actually serving through the proxy right now.

    This is what answers "is anything using this certificate": nginx-proxy generates a vhost only
    for a container publishing VIRTUAL_HOST, so a domain absent here has a certificate and nobody
    behind it -- a stopped bench, a container never started, or a domain the bench stopped serving.
    Bench domains are included; `_get_non_bench_domains_from_nginx` is this set minus them.
    """
    try:
        nginx_container_name = services_manager.compose_file_manager.get_container_names().get("nginx-proxy")
        if not nginx_container_name:
            return set()

        result = subprocess.run(
            ["docker", "exec", nginx_container_name, "cat", "/etc/nginx/conf.d/default.conf"],
            capture_output=True,
            text=True,
            timeout=10,
        )

        if result.returncode != 0:
            return set()

        # docker-gen output marks each upstream with a '# domain.com/' comment line just before
        # its 'upstream domain.com {' block; the domains are parsed from those marker lines.
        domain_pattern = r"^# (.+?)/$"

        detected_domains = set()
        for line in result.stdout.split("\n"):
            match = re.match(domain_pattern, line)
            if match:
                detected_domains.add(match.group(1))
        return detected_domains

    except Exception as e:
        # A listing must never fail because the proxy could not be read; the caller degrades to
        # "unknown" rather than refusing to print the certificates.
        logger.debug(f"proxy vhost scan failed: {e}")
        return set()


def _get_non_bench_domains_from_nginx(services_manager) -> list[str]:
    """
    Detect domains being proxied by nginx-proxy that are NOT Frappe benches.

    Returns list of domain names found in nginx config that:
    - Have active backends (VIRTUAL_HOST containers)
    - Are not managed by FM benches
    """
    try:
        detected_domains = proxy_backend_domains(services_manager)
        if not detected_domains:
            return []
        bench_service = BenchService(CLI_BENCHES_DIRECTORY, services_manager)
        benches = bench_service.get_bench_names()

        bench_domains = set()
        for bench_name in benches:
            try:
                output = SilentOutputHandler()
                bench = Bench.get_object(bench_name, services_manager, output_handler=output)
                bench_domains.update(bench.bench_config.domains)
            except Exception as e:
                logger.debug(f"cert scan skipped {bench_name}: {e}")
                continue
        non_bench_domains = detected_domains - bench_domains
        return sorted(list(non_bench_domains))

    except Exception as e:
        return []


def _external_certificate_rows(services_manager, output) -> list[dict]:
    """Structured per-domain external certificate facts: the data source `--json` reads,
    mirroring `_list_external_certificates`'s classification without the display formatting
    (icons, "N/A", the getting-started hint) that exists only for a terminal.
    """
    external_config_path = services_manager.path / "nginx-proxy" / "external_domains.toml"
    external_manager = ExternalDomainConfigManager(external_config_path)

    external_domains = external_manager.list_domains()
    detected_domains = _get_non_bench_domains_from_nginx(services_manager)

    external_domain_names = {d.domain for d in external_domains}
    non_ssl_domains = [d for d in detected_domains if d not in external_domain_names]

    standalone_nginx = _build_standalone_nginx(services_manager)
    orphan_domains = sorted(set(standalone_nginx.managed_configs()) - external_domain_names)

    _storage_config, link_manager = _build_certificate_storage(services_manager)

    def serving(domain: str) -> str:
        if domain in detected_domains:
            return "backend"
        state = standalone_nginx.config_state(domain)
        return state if state else "none"

    rows: list[dict] = []

    for domain_config in external_domains:
        domain = domain_config.domain

        expiry = None
        days_left = None
        renewal = None
        try:
            _privkey_path, fullchain_path = link_manager.get_certificate_paths(domain)

            expiry_date = get_certificate_expiry_date(fullchain_path)
            if expiry_date:
                expiry = expiry_date.isoformat()
                now = datetime.now(UTC)
                days_left = (expiry_date - now).days
                needs_renewal = days_left <= SSL_RENEW_BEFORE_DAYS
                renewal = "due" if needs_renewal else "ok"
                status = "issued"
            else:
                status = "unknown"
        except Exception as e:
            output.debug(f"Error getting certificate status for {domain}: {e}")
            status = "missing"

        served = serving(domain)
        # The no-vhost repair matters only to an http01 renewal, which needs the challenge
        # path answering; dns01, dev and custom renew (or decline to) without a vhost.
        if served == "none" and domain_config.ssl_type == "letsencrypt" and (domain_config.challenge_type or "http01") == "http01":
            renewal = "no_vhost"
        # fm holds no bytes to renew a custom import from; "due" would promise a renewal
        # that the renew command then refuses.
        if domain_config.ssl_type == "custom" and renewal == "due":
            renewal = "manual"

        rows.append(
            {
                "domain": domain,
                "certificate_type": domain_config.ssl_type,
                "status": status,
                "serving": served,
                "expiry": expiry,
                "days_until_expiry": days_left,
                "renewal": renewal,
                "dns_provider": domain_config.dns_provider,
            }
        )

    for domain in orphan_domains:
        rows.append(
            {
                "domain": domain,
                "certificate_type": "none",
                "status": "orphan",
                "serving": serving(domain),
                "expiry": None,
                "days_until_expiry": None,
                "renewal": None,
                "dns_provider": None,
            }
        )

    for domain in non_ssl_domains:
        rows.append(
            {
                "domain": domain,
                "certificate_type": "none",
                "status": "no_ssl",
                "serving": "backend",
                "expiry": None,
                "days_until_expiry": None,
                "renewal": None,
                "dns_provider": None,
            }
        )

    return rows


def _external_cert_meta(row: dict) -> str:
    """Headline meta for one external domain's card: status is a WORD first (text carries state;
    the token only enhances it), then what actually answers for the hostname -- a certificate is
    not evidence anything serves the domain, a domain whose vhost went missing keeps a perfectly
    valid certificate and serves nginx-proxy's default 503.
    """
    return f"{cert_status_word(row['status'])} [fm.muted]· serving:{row['serving']}[/fm.muted]"


def _external_certificate_card(row: dict) -> railcard.Card:
    """One external domain's certificate as a card: built from the exact `_external_certificate_rows`
    row `--json` reads, so a card and the structured payload can never disagree.
    """
    card = railcard.Card(row["domain"], _external_cert_meta(row), active=row["status"] == "issued")

    if row["certificate_type"] != "none":
        card.fact("type", row["certificate_type"])
    if row["expiry"] is not None:
        card.fact("expiry", cert_expiry_words(row["expiry"]))
    if row["days_until_expiry"] is not None:
        card.fact("days left", str(row["days_until_expiry"]))
    if row["renewal"] is not None:
        card.fact("renewal", row["renewal"].replace("_", " "))
    if row.get("dns_provider"):
        card.fact("dns account", row["dns_provider"])

    return card


def _list_external_certificates(ctx: typer.Context):
    """List all external domain SSL certificates and detected non-SSL domains: one card per
    domain, built from the same rows `--json` reads (never a second, display-only computation of
    the same facts).
    """

    services_manager = ctx.obj["services"]
    output = get_output_handler(ctx)

    if output.wants_structured_data:
        output.print_data(_external_certificate_rows(services_manager, output))
        return

    rows = _external_certificate_rows(services_manager, output)

    if not rows:
        output.print("No external domains or SSL certificates configured", emoji_code=":information:")
        output.print("", emoji_code="")
        output.print("To add an external certificate:", emoji_code="")
        output.print("  fmx ssl add --standalone <domain>", emoji_code="")
        return

    output.print_data(railcard.cards([_external_certificate_card(row) for row in rows]))

    if any(row["status"] == "no_ssl" for row in rows):
        output.info("\n[fm.warn]💡 Tip: Add SSL certificates for non-SSL domains:[/fm.warn]", emoji_code="")
        output.info("[fm.muted]  fmx ssl add --standalone <domain>[/fm.muted]", emoji_code="")


def _renew_external_certificate(ctx: typer.Context, domain: str, test_ca: bool, force: bool = False):
    """Renew SSL certificate for a specific external domain."""

    services_manager = ctx.obj["services"]
    set_context(operation="ssl-renew-external")
    output = get_output_handler(ctx)

    external_config_path = services_manager.path / "nginx-proxy" / "external_domains.toml"
    external_manager = ExternalDomainConfigManager(external_config_path)

    if not external_manager.domain_exists(domain):
        output.display_error(f"No external certificate found for domain '{domain}'")
        output.print("To list external certificates: fmx ssl list --standalone", emoji_code="")
        raise typer.Exit(2)

    # The HTTP-01 challenge is answered by the `location ^~ /.well-known/acme-challenge/` inside
    # this domain's standalone vhost. If that file went missing the renewal cannot succeed, and it
    # fails at the CA rather than anywhere fm would notice -- so repair it first, here, instead of
    # assuming the block written at `add` time is still on disk.
    repaired = services_manager.reconcile_standalone_vhosts()
    if repaired:
        services_manager.nginx_controller.reload()
        output.effect(f"Restored missing nginx configuration for: {', '.join(repaired)}", emoji_code=":wrench:")

    output.change_head(f"Renewing certificate for {domain}")

    try:
        cert = external_manager.to_ssl_certificate(domain)
        if not cert:
            raise ValueError(f"Could not create certificate object for {domain}")

        storage_config, link_manager = _build_certificate_storage(services_manager)
        nginx_controller = services_manager.nginx_controller

        cert_manager = _build_certificate_manager([cert], storage_config, link_manager, nginx_controller, output)

        with spinner(output, f"Renewing certificate for {domain}"):
            cert_manager.renew_certificate(domain=domain, test_ca=test_ca, force=force)
        output.effect(f"Certificate renewal for {domain} completed", emoji_code=":white_check_mark:")

    # A not-yet-due certificate is a healthy state, not a failure: renew_certificate raises this
    # before any acme.sh call. The bench path in renew.py warns and exits 0; match it, otherwise
    # `--all` reports every healthy domain as a failure.
    except SSLCertificateNotDueForRenewalError as e:
        output.warning(e.message)
        return

    # A custom certificate has no bytes fm could renew from; the bench path warns the same
    # way. Exit 0: on a scheduled `ssl renew all --standalone` this is advice, not a failure.
    except SSLCertificateManualRenewalRequired as e:
        output.warning(e.message)
        output.print(
            f"  Re-import: fmx ssl remove --standalone {domain} --yes, then "
            f"fmx ssl add {domain} --standalone --custom --cert <file> --key <file>",
            emoji_code="",
        )
        return

    except Exception as e:
        output.display_error(
            f"Failed to renew certificate for {domain}: {e}. The current certificate is "
            "unaffected and keeps serving until it expires."
        )
        raise typer.Exit(1)


def _renew_all_external_certificates(ctx: typer.Context, test_ca: bool, force: bool = False):
    """Renew all external domain SSL certificates."""

    services_manager = ctx.obj["services"]
    set_context(operation="ssl-renew-external-all")
    output = get_output_handler(ctx)

    external_config_path = services_manager.path / "nginx-proxy" / "external_domains.toml"
    external_manager = ExternalDomainConfigManager(external_config_path)

    external_domains = external_manager.list_domains()

    if not external_domains:
        output.print("No external SSL certificates to renew", emoji_code=":information:")
        return

    output.change_head(f"Renewing {len(external_domains)} external certificate(s)")

    failed: list[str] = []

    for domain_config in external_domains:
        domain = domain_config.domain
        try:
            _renew_external_certificate(ctx, domain, test_ca, force)
        except typer.Exit as e:
            # click.exceptions.Exit carries no message (`str(e)` is empty); catching it as a bare
            # Exception would print an empty error and swallow the nonzero exit already signalled.
            if e.exit_code == 0:
                continue
            output.warning(f"Failed to renew {domain}: renewal exited with code {e.exit_code} (reason reported above)")
            failed.append(domain)
        except Exception as e:
            output.warning(f"Failed to renew {domain}: {e}")
            failed.append(domain)

    if failed:
        output.display_error(
            f"Failed to renew {len(failed)} of {len(external_domains)} certificate(s): "
            f"{', '.join(failed)}. Each keeps serving its current certificate until it expires; "
            "see the errors above for each domain."
        )
        raise typer.Exit(1)
