from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands.arguments import BenchDomainAllArgument
from frappe_manager.output_manager import spinner
from frappe_manager.site_manager.exceptions import BenchSSLCertificateNotIssued
from frappe_manager.site_manager.site import Bench
from frappe_manager.ssl_manager.certificate_exceptions import (
    SSLCertificateManualRenewalRequired,
    SSLCertificateNotDueForRenewalError,
)
from frappe_manager.utils.callbacks import RESERVED_BENCH_NAME, prompt_for_bench_selection, resolve_bench_targets
from frappe_manager.utils.site import resolve_known_name

from .external_helpers import _renew_all_external_certificates, _renew_external_certificate
from .helpers import get_output_handler


@example(
    "Renew every certificate on a bench",
    "{benchname}",
    benchname="mybench",
)
@example(
    "Renew one domain",
    "{benchname}/example.com",
    benchname="mybench",
)
@example(
    "Renew every certificate on one bench, named explicitly",
    "{benchname}/all",
    benchname="mybench",
)
@example(
    "Renew every bench",
    "all",
    detail="'all' goes where a bench name goes. One bench failing is reported and the rest still renew.",
)
@example(
    "Renew an external domain",
    "example.com --standalone",
    detail="An external domain belongs to no bench, so it is named bare rather than as an address.",
)
@example(
    "Renew one that is not due yet",
    "{benchname}/example.com --force",
    benchname="mybench",
)
def renew(
    ctx: typer.Context,
    address: BenchDomainAllArgument = None,
    standalone: Annotated[bool, typer.Option("--standalone", help="Renew an external (non-bench) domain.")] = False,
    test_ca: Annotated[bool, typer.Option("--test-ca", help="Renew against Let's Encrypt's test CA (staging): real challenges and issuance, no production rate-limit cost; the live certificate and system stay untouched.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Renew even when the certificate is not due.")] = False,
):
    """
    Renew SSL certificates before they expire.

    Renews every certificate of one bench by default, or a single one when the address names a domain. 'all' covers every bench, and --standalone switches to the external Docker project domains.

    A certificate that is not yet due is reported and left alone, unless you pass --force.

    A failing bench does not stop the run: the failure is reported, the remaining benches still renew, and the command exits nonzero naming every bench that failed, which is what a scheduled run should check. 'all' with --standalone reports and exits the same way across the external domains.
    """

    # The address's second segment, put there by `bench_domain_callback`.
    domain = ctx.obj.get("domain") if ctx.obj else None

    if standalone:
        if domain:
            output = get_output_handler(ctx)
            output.display_error(
                "An external domain belongs to no bench, so --standalone takes a bare domain: "
                f"use 'fmx ssl renew {domain} --standalone'."
            )
            raise typer.Exit(2)
        if address == RESERVED_BENCH_NAME:
            _renew_all_external_certificates(ctx, test_ca, force)
            return
        if not address:
            output = get_output_handler(ctx)
            output.display_error("Domain required for standalone renewal")
            output.data_raw(ctx.get_help())
            raise typer.Exit(2)
        _renew_external_certificate(ctx, address, test_ca, force)
        return

    services_manager = ctx.obj["services"]

    if address != RESERVED_BENCH_NAME:
        address = prompt_for_bench_selection(address)
        if not address:
            output = get_output_handler(ctx)
            output.display_error("Benchname required in bench mode")
            output.data_raw(ctx.get_help())
            raise typer.Exit(2)

    targets = resolve_bench_targets(address)
    output = get_output_handler(ctx)
    failed: list[str] = []

    for address in targets:
        # Inside the loop, and inside the try below, because a bench whose config will not load used
        # to escape as itself and take every remaining bench with it: on a command run from cron,
        # one broken bench silently meant nothing after it was renewed.
        try:
            bench = Bench.get_object(address, services_manager, output_handler=output)
        except Exception as e:
            output.display_error(f"Could not load bench {address}: {e}")
            failed.append(address)
            continue

        output.change_head(f"Renew certificate for {address}")
        try:
            if domain and domain != RESERVED_BENCH_NAME:
                cert_domains = [cert.domain for cert in bench.certificate_manager.certificates]
                # Matched against the certificates this bench HOLDS, which is the set renew acts on
                # -- a served domain with no certificate is a different refusal, the one below.
                target = resolve_known_name(domain, cert_domains)
                if target is None:
                    output.display_error(
                        f"No SSL certificate found for domain '{domain}'.\n"
                        f"Configured certificates: {', '.join(cert_domains) if cert_domains else 'None'}\n"
                        f"To add a certificate, use: fmx ssl add {address}/{domain}",
                    )
                    raise typer.Exit(2)
                domain = target

                with spinner(output, f"Renewing certificate for {domain}"):
                    renewed = bench.ssl.renew_certificate(domain, test_ca=test_ca, force=force)
                if not test_ca and not renewed:
                    failed.append(address)
            else:
                # No domain, or `BENCH/all`: every certificate the bench holds. The two mean the
                # same thing, because a bench's certificates ARE its domains' certificates.
                with spinner(output, f"Renewing certificates for {address}"):
                    all_renewed = bench.ssl.renew_all_certificates(test_ca=test_ca, force=force)
                if not test_ca and not all_renewed:
                    failed.append(address)
        except (
            BenchSSLCertificateNotIssued,
            SSLCertificateNotDueForRenewalError,
            SSLCertificateManualRenewalRequired,
        ) as e:
            output.warning(e.message)
        except typer.Exit:
            raise
        except Exception as e:
            # Report and carry on. Aborting here meant one bench's ACME failure left every bench
            # after it unrenewed, which on a scheduled run is discovered when a certificate expires.
            output.display_error(
                f"Failed to renew certificate(s) for {address}: {e}. They keep serving their "
                "current certificate until it expires."
            )
            failed.append(address)

    if failed:
        output.display_error(
            f"Renewal failed for: {', '.join(failed)}. Each keeps serving its current certificate "
            "until it expires; see the errors above for each bench."
        )
        raise typer.Exit(1)
