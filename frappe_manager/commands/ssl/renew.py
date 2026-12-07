from typing import Annotated

import typer
from typer_examples import example

from frappe_manager.commands.arguments import BenchDomainAllArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.output_manager import spinner
from frappe_manager.site_manager.exceptions import BenchSSLCertificateNotIssued
from frappe_manager.site_manager.site import Bench
from frappe_manager.ssl_manager.certificate_exceptions import (
    SSLCertificateManualRenewalRequired,
    SSLCertificateNotDueForRenewalError,
)
from frappe_manager.utils.callbacks import RESERVED_BENCH_NAME, prompt_for_bench_selection, resolve_bench_targets
from frappe_manager.utils.site import resolve_known_name

from .external_helpers import _external_certificate_rows, _renew_all_external_certificates, _renew_external_certificate
from .helpers import get_output_handler


def _issuer(certificate_type: str, test_ca: bool) -> str:
    """The CA that actually renewed the certificate: Let's Encrypt staging under --test-ca,
    production otherwise, and the type itself for dev/custom, which never touch an ACME server.
    """
    if certificate_type == "letsencrypt" and test_ca:
        return "letsencrypt_staging"
    return certificate_type


def _bench_renew_result(bench: Bench, benchname: str, domain: str | None, *, test_ca: bool, outcome: str) -> dict:
    """The certificate(s) `--json` reports for one bench's renewal pass: every domain-specific
    certificate when `domain` is None (the bench's whole estate was renewed), one row otherwise.
    Read back from `bench.certificate_manager` (already updated in place by the renewal call
    this result follows), the same source `fmx ssl list` reads.
    """
    certificates = []
    for cert_row in bench.certificate_manager.list_certificates():
        if domain is not None and cert_row["domain"] != domain:
            continue
        certificate_type = cert_row["ssl_type"]
        certificates.append(
            {
                "domain": cert_row["domain"],
                "certificate_type": certificate_type,
                "issuer": _issuer(certificate_type, test_ca),
                "status": "issued" if cert_row["exists"] else "not_issued",
                "expiry": cert_row["expiry_date"].isoformat() if cert_row["expiry_date"] else None,
                "days_until_expiry": cert_row["days_until_expiry"],
            }
        )
    return {
        "bench": benchname,
        "domain": domain,
        "outcome": outcome,
        "test_ca": test_ca,
        "certificates": certificates,
    }


def _external_renew_outcome(after: dict, before: dict | None, *, test_ca: bool) -> dict:
    """One external domain's renewal result, built from two already-public certificate snapshots
    (taken before and after the attempt): the per-domain loop inside `_renew_all_external_certificates`
    only prints, so comparing its own before/after state is the only way to see what it did.
    """
    if test_ca:
        outcome = "rehearsed"
    elif before is None:
        outcome = "unknown"
    elif after["expiry"] != before["expiry"]:
        outcome = "renewed"
    elif before.get("renewal") != "due":
        outcome = "skipped"
    else:
        outcome = "failed"

    return {
        "domain": after["domain"],
        "certificate_type": after["certificate_type"],
        "issuer": _issuer(after["certificate_type"], test_ca),
        "status": after["status"],
        "expiry": after["expiry"],
        "days_until_expiry": after["days_until_expiry"],
        "test_ca": test_ca,
        "outcome": outcome,
    }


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
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Renew SSL certificates before they expire.

    Renews every certificate of one bench by default, or a single one when the address names a domain. 'all' covers every bench, and --standalone switches to the external Docker project domains.

    A certificate that is not yet due is reported and left alone, unless you pass --force.

    A failing bench does not stop the run: the failure is reported, the remaining benches still renew, and the command exits nonzero naming every bench that failed, which is what a scheduled run should check. 'all' with --standalone reports and exits the same way across the external domains.
    """

    if json_result:
        get_output_handler(ctx).set_json_results()
        _apply_fields(fields)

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
            output = get_output_handler(ctx)
            wants_data = output.wants_structured_data
            services_manager = ctx.obj["services"]
            before = (
                {row["domain"]: row for row in _external_certificate_rows(services_manager, output)}
                if wants_data
                else {}
            )
            exit_error: typer.Exit | None = None
            try:
                _renew_all_external_certificates(ctx, test_ca, force)
            except typer.Exit as e:
                exit_error = e
            if wants_data:
                after = _external_certificate_rows(services_manager, output)
                output.print_data(
                    [
                        _external_renew_outcome(row, before.get(row["domain"]), test_ca=test_ca)
                        for row in after
                    ]
                )
            if exit_error is not None:
                raise exit_error
            return
        if not address:
            output = get_output_handler(ctx)
            output.display_error("Domain required for standalone renewal")
            output.data_raw(ctx.get_help())
            raise typer.Exit(2)
        _renew_external_certificate(ctx, address, test_ca, force)

        output = get_output_handler(ctx)
        if output.wants_structured_data:
            services_manager = ctx.obj["services"]
            row = next(
                (r for r in _external_certificate_rows(services_manager, output) if r["domain"] == address),
                None,
            )
            if row:
                output.print_data(
                    {
                        "domain": row["domain"],
                        "certificate_type": row["certificate_type"],
                        "issuer": _issuer(row["certificate_type"], test_ca),
                        "status": row["status"],
                        "expiry": row["expiry"],
                        "days_until_expiry": row["days_until_expiry"],
                        "test_ca": test_ca,
                    }
                )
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
    results: list[dict] = []

    for address in targets:
        # Inside the loop, and inside the try below, because a bench whose config will not load used
        # to escape as itself and take every remaining bench with it: on a command run from cron,
        # one broken bench silently meant nothing after it was renewed.
        try:
            bench = Bench.get_object(address, services_manager, output_handler=output)
        except Exception as e:
            output.display_error(f"Could not load bench {address}: {e}")
            failed.append(address)
            results.append(
                {"bench": address, "domain": domain or None, "outcome": "failed", "error": str(e), "test_ca": test_ca}
            )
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
                    raise typer.Exit(2)  # noqa: TRY301 -- a refusal, not an outcome this loop records
                domain = target

                with spinner(output, f"Renewing certificate for {domain}"):
                    renewed = bench.ssl.renew_certificate(domain, test_ca=test_ca, force=force)
                if not test_ca and not renewed:
                    failed.append(address)
                results.append(
                    _bench_renew_result(
                        bench, address, domain, test_ca=test_ca, outcome="renewed" if renewed else "failed"
                    )
                )
            else:
                # An interrupted `fmx ssl add` can leave a certificate live with no
                # `[[ssl.certificates]]` entry: `renew_all_certificates` below only ever sees the
                # recorded ones, so without this it renews those, reports success, and never even
                # looks at the unrecorded one -- exactly the silent skip B28 exists to close.
                pending_adds = sorted(
                    d for d, r in bench.bench_config.ssl_pending.items() if r.action == "add"
                )
                for pending_domain in pending_adds:
                    output.display_error(
                        f"SSL add for {pending_domain} on {address} did not finish, so fmx is not renewing it\n"
                        f"  Finish it:  fmx ssl add {address}/{pending_domain}\n"
                        f"  Undo it:    fmx ssl remove {address}/{pending_domain}"
                    )
                if pending_adds and address not in failed:
                    failed.append(address)
                    results.append(
                        {
                            "bench": address,
                            "domain": None,
                            "outcome": "failed",
                            "reason": f"unfinished add: {', '.join(pending_adds)}",
                            "test_ca": test_ca,
                        }
                    )

                # No domain, or `BENCH/all`: every certificate the bench holds. The two mean the
                # same thing, because a bench's certificates ARE its domains' certificates.
                with spinner(output, f"Renewing certificates for {address}"):
                    all_renewed = bench.ssl.renew_all_certificates(test_ca=test_ca, force=force)
                if not test_ca and not all_renewed and address not in failed:
                    failed.append(address)
                results.append(
                    _bench_renew_result(
                        bench, address, None, test_ca=test_ca, outcome="renewed" if all_renewed else "failed"
                    )
                )
        except (
            BenchSSLCertificateNotIssued,
            SSLCertificateNotDueForRenewalError,
            SSLCertificateManualRenewalRequired,
        ) as e:
            output.warning(e.message)
            results.append(
                {"bench": address, "domain": domain or None, "outcome": "skipped", "reason": e.message, "test_ca": test_ca}
            )
        except typer.Exit:
            raise
        except Exception as e:
            # Report and carry on. Aborting here meant one bench's ACME failure left every bench
            # after it unrenewed, which on a scheduled run is discovered when a certificate expires.
            output.display_error(
                f"Failed to renew certificate(s) for {address}: {e}. They keep serving their "
                "current certificate until it expires."
            )
            # `address` may already be in `failed` from the unfinished-add check above (line ~273)
            # if THAT bench's certificates then also raised here -- without the guard it would be
            # reported (and counted) twice for the same run.
            if address not in failed:
                failed.append(address)
            results.append(
                {"bench": address, "domain": domain or None, "outcome": "failed", "error": str(e), "test_ca": test_ca}
            )

    if output.wants_structured_data:
        output.print_data(results)

    if failed:
        output.display_error(
            f"Renewal failed for: {', '.join(failed)}. Each keeps serving its current certificate "
            "until it expires; see the errors above for each bench."
        )
        raise typer.Exit(1)
