from pathlib import Path
from typing import Annotated

import typer
from typer._click.core import ParameterSource
from typer_examples import example

from frappe_manager.commands.arguments import BenchDomainArgument, JsonFieldsOption, JsonResultOption, _apply_fields
from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.site_manager.site import Bench
from frappe_manager.ssl_manager import LETSENCRYPT_PREFERRED_CHALLENGE
from frappe_manager.utils.callbacks import RESERVED_BENCH_NAME, address_refusal, prompt_for_bench_selection
from frappe_manager.utils.process_lock import bench_lock_scope

from .bench_helpers import _add_bench_certificate, _prompt_for_domain, _resolve_domains
from .external_helpers import _add_external_certificate, _external_certificate_rows
from .helpers import get_output_handler


def _issuer(certificate_type: str, test_ca: bool) -> str:
    """The CA that actually minted the certificate: Let's Encrypt staging under --test-ca,
    production otherwise, and the type itself for dev/custom, which never touch an ACME server.
    """
    if certificate_type == "letsencrypt" and test_ca:
        return "letsencrypt_staging"
    return certificate_type


def _refuse_http01_on_a_moved_proxy(ctx, challenge, dev: bool, custom: bool) -> None:
    """Refuse HTTP-01 when the proxy is not on port 80.

    The CA dials port 80 at the public name directly, so a moved proxy port makes every issuance
    and renewal fail there with no workaround -- and otherwise only surfaces ~60 days later, at
    expiry. Not `--dev`/`--custom`, which issue nothing through ACME.

    Called after each mode has validated its address, never before: a policy refusal that beats
    the arity check answers a question the operator has not asked yet.
    """
    if challenge != LETSENCRYPT_PREFERRED_CHALLENGE.http01 or dev or custom:
        return
    if FMConfigManager.import_from_toml().proxy.http_port == 80:
        return

    output = get_output_handler(ctx)
    output.display_error(
        "--challenge http01 needs the proxy on port 80 (the CA dials it directly). "
        "Use --challenge dns01, --dev, or --custom instead."
    )
    raise typer.Exit(1)


@example(
    "Issue a certificate for a bench domain",
    "{benchname}/example.com",
    detail="Naming just the bench with no domain offers its configured domains to pick from, but only with a terminal attached; a script or a --json run must name BENCH/DOMAIN, or BENCH/all for every domain the bench serves.",
    benchname="mybench",
)
@example(
    "Issue one when the domain has no public A record",
    "{benchname}/example.com --challenge dns01",
    detail="DNS-01 needs provider credentials, see fmx ssl dns-config.",
    benchname="mybench",
)
@example(
    "Rehearse against the staging server first",
    "{benchname}/example.com --test-ca",
    benchname="mybench",
)
@example(
    "Issue for every domain the bench serves",
    "{benchname}/all",
    detail="One certificate per hostname, each site's own name and its aliases. Bare 'all' is refused here: issuing across every bench at once can cross Let's Encrypt's rate limit.",
    benchname="mybench",
)
@example(
    "Issue for an external Docker project",
    "example.com --standalone",
)
@example(
    "Import an operator-issued certificate",
    "{benchname}/example.com --custom \\\n    --cert ./example.com.crt --key ./example.com.key",
    detail="No issuance: fmx copies the files in, links them into the global proxy, and restarts it. Add --ca to also trust a private CA for outbound self-calls once you run 'fmx start BENCH' to apply the updated compose.",
    benchname="mybench",
)
@example(
    "Validate through a delegated zone",
    "{benchname}/example.com --challenge dns01 --cname acme.example.net",
    detail="acme.sh looks for _acme-challenge.acme.example.net instead of the bench's own zone.",
    benchname="mybench",
)
@example(
    "Authenticate DNS-01 against a second Cloudflare account",
    "{benchname}/example.com --challenge dns01 --dns-provider acct-b",
    detail="acct-b is a label stored by fmx ssl dns-config cloudflare --name acct-b, at either global or bench scope.",
    benchname="mybench",
)
def add_certificate(
    ctx: typer.Context,
    address: BenchDomainArgument = None,
    challenge: Annotated[
        LETSENCRYPT_PREFERRED_CHALLENGE,
        typer.Option("--challenge", "-c", help="ACME validation method."),
    ] = LETSENCRYPT_PREFERRED_CHALLENGE.http01,
    cname: Annotated[
        str | None,
        typer.Option("--cname", metavar="DOMAIN", help="Delegated zone for _acme-challenge. dns01 only."),
    ] = None,
    dns_provider: Annotated[
        str | None,
        typer.Option(
            "--dns-provider",
            help="Label of the \\[ssl.dns_providers] credential set that authenticates this domain, from fmx ssl dns-config cloudflare --name. Omit for the default account. dns01 only.",
        ),
    ] = None,
    test_ca: Annotated[
        bool,
        typer.Option(
            "--test-ca",
            help="Rehearse against Let's Encrypt staging. Nothing is kept: no certificate, no nginx change.",
        ),
    ] = False,
    standalone: Annotated[
        bool,
        typer.Option(
            "--standalone",
            help="For an external Docker project on the fm-frontend-network network.",
        ),
    ] = False,
    dev: Annotated[
        bool,
        typer.Option(
            "--dev",
            help="Issue from fmx's local CA, so no internet or public DNS is needed.",
        ),
    ] = False,
    skip_dns_check: Annotated[
        bool,
        typer.Option(
            "--skip-dns-check",
            help="Skip the DNS pre-check. Standalone mode, or a bench dns01 issuance with --cname.",
        ),
    ] = False,
    wait_for_dns: Annotated[
        bool,
        typer.Option(
            "--wait-for-dns",
            help="Wait up to 5 min for the CNAME. Standalone mode, or a bench dns01 issuance with --cname.",
        ),
    ] = False,
    custom: Annotated[
        bool,
        typer.Option(
            "--custom",
            help="Import an operator-supplied certificate instead of issuing one. Needs --cert and --key.",
        ),
    ] = False,
    cert: Annotated[
        Path | None,
        # readable=False on all three: click's implicit readable=True would fail with its own
        # wording before the "file not found" check below, or CustomCertificateService._read_file's
        # own readability wrapping, ever runs.
        typer.Option("--cert", help="Certificate file (PEM). --custom only.", readable=False),
    ] = None,
    key: Annotated[
        Path | None,
        typer.Option("--key", help="Private key file (PEM), unencrypted. --custom only.", readable=False),
    ] = None,
    ca: Annotated[
        Path | None,
        typer.Option(
            "--ca",
            help="CA bundle file (PEM). Optional; when given, bench containers trust it for outbound self-calls once you run 'fmx start BENCH' to apply the updated compose. --custom only.",
            readable=False,
        ),
    ] = None,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Replace an existing custom certificate without asking for confirmation."),
    ] = False,
    json_result: JsonResultOption = False,
    fields: JsonFieldsOption = None,
):
    """
    Issue or import an SSL certificate for a domain and point nginx at it.

    Bench mode takes a bench name and one of its configured domains (add new ones with fmx domain add BENCH DOMAIN). Naming just the bench offers its domains to pick from, but only with an interactive terminal attached; a script or a --json run must name BENCH/DOMAIN, or BENCH/all for every domain the bench serves. --standalone issues for an external Docker project instead.

    --dev also installs fmx's dev CA into the host's trust stores, which needs sudo; that step can fail without failing the command, since the certificate is already issued by the time it runs, and fmx ssl ca install redoes just the trust-store step on its own.
    """

    if json_result:
        get_output_handler(ctx).set_json_results()
        _apply_fields(fields)

    # An external domain has no bench, so only the global [ssl.dns_providers] labels can
    # authenticate it; the resolve preflight below checks exactly that scope.

    if custom and standalone and ca:
        output = get_output_handler(ctx)
        output.display_error(
            "--ca is bench mode only: fmx does not manage an external project's containers, so it "
            "has nothing to install the trust into. Trust the CA inside your own project instead."
        )
        raise typer.Exit(2)

    if dev and standalone and test_ca:
        output = get_output_handler(ctx)
        output.display_error("--test-ca is not applicable to --dev (there is no staging CA for fmx's local CA)")
        raise typer.Exit(2)

    if dev and cname:
        output = get_output_handler(ctx)
        output.display_error("--cname is not applicable to dev certificates")
        raise typer.Exit(2)

    if dev and dns_provider:
        output = get_output_handler(ctx)
        output.display_error("--dns-provider is not applicable to dev certificates")
        raise typer.Exit(2)

    # Both steer a DNS pre-check. Standalone's Let's Encrypt path always has one; a bench run
    # only has one when --cname names a delegation to verify. Dev and custom have no challenge,
    # so there is no check to steer either way.
    if (dev or custom) and (skip_dns_check or wait_for_dns):
        output = get_output_handler(ctx)
        flag = "--skip-dns-check" if skip_dns_check else "--wait-for-dns"
        which = "--dev" if dev else "--custom"
        output.display_error(f"{flag} is not applicable to {which}: there is no ACME challenge, so no DNS pre-check")
        raise typer.Exit(2)

    if skip_dns_check and not standalone and not cname:
        output = get_output_handler(ctx)
        output.display_error(
            "--skip-dns-check needs --standalone or --cname; a bench certificate without a delegation "
            "has no DNS pre-check, so there is nothing to skip"
        )
        raise typer.Exit(2)

    if wait_for_dns and not standalone and not cname:
        output = get_output_handler(ctx)
        output.display_error(
            "--wait-for-dns needs --standalone or --cname; a bench certificate without a delegation "
            "has no DNS propagation to wait on"
        )
        raise typer.Exit(2)

    if custom and dev:
        output = get_output_handler(ctx)
        output.display_error("--custom cannot be used with --dev")
        raise typer.Exit(2)

    if custom and test_ca:
        output = get_output_handler(ctx)
        output.display_error(
            "--custom cannot be used with --test-ca: there is no staging server to rehearse an import against"
        )
        raise typer.Exit(2)

    if custom and cname:
        output = get_output_handler(ctx)
        output.display_error("--cname is not applicable to --custom (there is no ACME challenge to delegate)")
        raise typer.Exit(2)

    if custom and dns_provider:
        output = get_output_handler(ctx)
        output.display_error("--dns-provider is not applicable to --custom (there is no ACME challenge to authenticate)")
        raise typer.Exit(2)

    # --challenge always defaults to http01 (LETSENCRYPT_PREFERRED_CHALLENGE.http01), so `challenge
    # is None` can never distinguish "the user asked for it" from "nothing was passed" -- only the
    # parameter source can. Mirrors restart.py's drain_explicit check.
    if custom and ctx.get_parameter_source("challenge") == ParameterSource.COMMANDLINE:
        output = get_output_handler(ctx)
        output.display_error("--challenge is not applicable to --custom: there is no ACME challenge to perform")
        raise typer.Exit(2)

    if not custom and (cert or key or ca):
        output = get_output_handler(ctx)
        output.display_error("--cert/--key/--ca require --custom")
        raise typer.Exit(2)

    if custom and (not cert or not key):
        output = get_output_handler(ctx)
        output.display_error("--custom requires both --cert and --key")
        raise typer.Exit(2)

    for flag_name, path in (("--cert", cert), ("--key", key), ("--ca", ca)):
        if path and not path.exists():
            output = get_output_handler(ctx)
            output.display_error(f"{flag_name} file not found: {path}")
            raise typer.Exit(2)

    # Checked only once the address is known (below, in both modes): a policy refusal that fires
    # before the arity check told an operator to "use --challenge dns01" when they had not named a
    # bench yet, which is unactionable advice about the wrong problem.

    # The address's second segment, put there by `bench_domain_callback`. In standalone mode there
    # is no bench, so the external domain arrives as the whole (unslashed) argument instead.
    domain = ctx.obj.get("domain") if ctx.obj else None

    if address == RESERVED_BENCH_NAME:
        output = get_output_handler(ctx)
        output.display_error(
            "'all' is not accepted here: issuing a certificate for every domain of every bench can "
            "cross Let's Encrypt's rate limit in one command. Name a bench, and use 'BENCH/all' for "
            "every domain of that one."
        )
        raise typer.Exit(2)

    if standalone:
        if domain:
            output = get_output_handler(ctx)
            output.display_error(
                "An external domain belongs to no bench, so --standalone takes a bare domain: "
                f"use 'fmx ssl add {domain} --standalone'."
            )
            raise typer.Exit(2)

        if not address:
            output = get_output_handler(ctx)
            output.display_error("Domain is required in standalone mode")
            output.data_raw(ctx.get_help())
            raise typer.Exit(2)

        _refuse_http01_on_a_moved_proxy(ctx, challenge, dev, custom)
        _add_external_certificate(
            ctx,
            address,
            challenge,
            cname,
            test_ca,
            skip_dns_check,
            wait_for_dns,
            dev=dev,
            dns_provider=dns_provider,
            custom=custom,
            cert_path=cert,
            key_path=key,
        )

        output = get_output_handler(ctx)
        # json_result is this command's own --json flag; a plain run must never re-read the
        # certificate just to decide not to print it.
        if json_result and output.wants_structured_data:
            certificate_type = "dev" if dev else "custom" if custom else "letsencrypt"
            services_manager = ctx.obj["services"]
            row = next(
                (r for r in _external_certificate_rows(services_manager, output) if r["domain"] == address),
                None,
            )
            output.print_data(
                {
                    "domain": address,
                    "certificate_type": certificate_type,
                    "issuer": _issuer(certificate_type, test_ca),
                    "status": row["status"] if row else "not_issued",
                    "expiry": row["expiry"] if row else None,
                    "days_until_expiry": row["days_until_expiry"] if row else None,
                    "test_ca": test_ca,
                    "issued": not test_ca,
                }
            )
        return

    address = prompt_for_bench_selection(address)

    if address:
        domain = _prompt_for_domain(ctx, address, domain)

    if not address or not domain:
        typed = address or ""
        bench_guess = "BENCH"
        if typed:
            from frappe_manager.site_manager.domain_conflict import build_global_domain_map
            from frappe_manager.utils.callbacks import _bench_names

            owner = build_global_domain_map().get(typed.lower())
            if owner:
                bench_guess = owner[0]
            else:
                benches = _bench_names()
                if len(benches) == 1:
                    bench_guess = benches[0]
        raise address_refusal(
            ctx,
            typed,
            takes=(
                "An address of the form BENCH/DOMAIN is required in bench mode, naming the "
                "hostname the certificate is for."
            ),
            corrected=f"{bench_guess}/{typed}" if typed else None,
            note=f"'{bench_guess}/all' issues one for every domain the bench serves",
        )

    _refuse_http01_on_a_moved_proxy(ctx, challenge, dev, custom)

    targets = _resolve_domains(ctx, address, domain)
    with bench_lock_scope(address, operation="ssl add", ctx=ctx):
        for target in targets:
            _add_bench_certificate(
                ctx,
                address,
                target,
                challenge,
                cname,
                test_ca,
                dev=dev,
                dns_provider=dns_provider,
                custom=custom,
                cert_path=cert,
                key_path=key,
                ca_path=ca,
                yes=yes,
                skip_dns_check=skip_dns_check,
                wait_for_dns=wait_for_dns,
            )

    output = get_output_handler(ctx)
    # json_result is this command's own --json flag; a plain run must never resolve the bench or
    # read its certificates just to decide not to print them.
    if json_result and output.wants_structured_data:
        certificate_type = "dev" if dev else "custom" if custom else "letsencrypt"
        services_manager = ctx.obj["services"]
        bench = Bench.get_object(address, services_manager, output_handler=output)
        cert_rows = {row["domain"]: row for row in bench.certificate_manager.list_certificates()}

        results = []
        for target in targets:
            cert_row = cert_rows.get(target)
            if cert_row and cert_row["exists"]:
                status = "issued"
                expiry = cert_row["expiry_date"].isoformat() if cert_row["expiry_date"] else None
                days_until_expiry = cert_row["days_until_expiry"]
            else:
                status = "not_issued"
                expiry = None
                days_until_expiry = None
            results.append(
                {
                    "domain": target,
                    "certificate_type": certificate_type,
                    "issuer": _issuer(certificate_type, test_ca),
                    "status": status,
                    "expiry": expiry,
                    "days_until_expiry": days_until_expiry,
                    "test_ca": test_ca,
                    "issued": not test_ca,
                }
            )
        output.print_data(results)
