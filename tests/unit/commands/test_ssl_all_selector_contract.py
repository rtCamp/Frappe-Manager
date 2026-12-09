"""What the address `all` does on the `fm ssl` commands, now that the flag is gone.

This file was a characterisation baseline: it pinned `fm ssl list --all` and `fm ssl renew --all`
before either became an address, including the parts that looked wrong, and said the rewrite was
free to change them deliberately as long as it changed this file in the same commit. This is that
change.

Four of the old pins are now asserted the other way round, and each says so where it stands:

- The selector is the literal benchname `all`, not a `--all` flag. The flag no longer exists on
  either command, which is asserted at the CLI boundary because "no such option" is what the
  operator meets.
- `renew all` reports a failing bench and carries on to the rest, then exits 1 naming what failed.
  The baseline pinned the opposite: the first unexpected failure took every remaining bench with
  it, so a cron run left certificates unrenewed and said nothing.
- A bench whose object will not construct is part of that same report-and-continue policy. It used
  to escape as itself from OUTSIDE the loop's try, which was not even the tolerated path.
- The commands take ONE positional address, `BENCH/DOMAIN`, not two positionals. `BENCH/all` is
  every domain the named bench serves, and a bare `all` is refused on `add` and `remove` because
  fanning either of those over every bench is a rate limit or a blast radius, not a convenience.
"""

import inspect
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.ssl.add import add_certificate
from frappe_manager.commands.ssl.list import _survey_line, list_certificates
from frappe_manager.commands.ssl.remove import remove_certificate
from frappe_manager.commands.ssl.renew import renew
from frappe_manager.exceptions import AddressRefusalError
from frappe_manager.site_manager.exceptions import BenchSSLCertificateNotIssued
from frappe_manager.ssl_manager.certificate_exceptions import SSLCertificateNotDueForRenewalError
from frappe_manager.utils.callbacks import RESERVED_BENCH_NAME

LIST_MODULE = "frappe_manager.commands.ssl.list"
RENEW_MODULE = "frappe_manager.commands.ssl.renew"
ADD_MODULE = "frappe_manager.commands.ssl.add"
REMOVE_MODULE = "frappe_manager.commands.ssl.remove"
BENCH_HELPERS = "frappe_manager.commands.ssl.bench_helpers"

BENCHES = ["alpha.localhost", "beta.localhost", "gamma.localhost"]
BENCH = "alpha.localhost"
DOMAINS = ["alpha.localhost", "shop.example.com"]

runner = CliRunner()


class _Harness:
    def __init__(self, stack: ExitStack, module: str):
        self.output = MagicMock(name="output_handler")
        # A bare MagicMock is truthy for any undefined attribute; wants_structured_data is now a
        # real property (default False on the base handler) that the human-report tests rely on.
        self.output.wants_structured_data = False
        self.ctx = MagicMock(name="ctx")
        self.ctx.obj = {"services": MagicMock(name="services_manager")}

        stack.enter_context(patch(f"{module}.get_output_handler", return_value=self.output))

    def address(self, domain: str) -> None:
        """The second segment of `BENCH/DOMAIN`, where `bench_domain_callback` puts it."""
        self.ctx.obj["domain"] = domain

    def printed(self) -> str:
        return "\n".join(str(c) for c in self.output.print.call_args_list)

    def raw(self) -> list[str]:
        return [c.args[0] for c in self.output.data_raw.call_args_list]

    def errors(self) -> str:
        return "\n".join(str(c) for c in self.output.display_error.call_args_list)


def _app(name, fn):
    app = typer.Typer()
    app.command(name)(fn)
    return app


def _said(result) -> str:
    """`result.output` with rich's box drawing and wrapping flattened, as in the CLI tests."""
    text = result.output
    for char in "│╭╮╰╯─":
        text = text.replace(char, " ")
    return " ".join(text.split())


def test_the_reserved_word_is_the_one_an_operator_types():
    """Every assertion below spells the selector out, so this ties them to the constant the
    commands compare against."""
    assert RESERVED_BENCH_NAME == "all"


# ------------------------------------------------------- the flag is gone, the address replaced it


@pytest.mark.parametrize(("name", "command"), [("list", list_certificates), ("renew", renew)])
def test_the_all_flag_no_longer_exists(name, command):
    """INVERTED. The baseline called both commands with `all=True`; there is no such parameter and
    no such option now, and an operator who types the old form must be told so rather than have it
    parsed as something else."""
    assert "all" not in inspect.signature(command).parameters

    result = runner.invoke(_app(name, command), ["--all"])

    assert result.exit_code == 2
    assert "No such option" in _said(result)


@pytest.mark.parametrize(
    ("name", "command"),
    [("add", add_certificate), ("renew", renew), ("remove", remove_certificate), ("list", list_certificates)],
)
def test_the_commands_take_one_positional_address(name, command):
    """INVERTED. `fm ssl add mybench example.com` was two positionals; the address is one word
    now, so the old form is an extra argument rather than a domain."""
    assert "domain" not in inspect.signature(command).parameters

    result = runner.invoke(_app(name, command), ["mybench", "example.com"])

    assert result.exit_code == 2
    assert "extra argument" in _said(result)


# --------------------------------------------------------------------------------- fm ssl list all


@pytest.fixture
def listing():
    with ExitStack() as stack:
        harness = _Harness(stack, LIST_MODULE)
        # The real `resolve_bench_targets` runs, so `all` expanding to the shared registry is the
        # code under test rather than a stub.
        harness.bench_names = stack.enter_context(
            patch("frappe_manager.utils.callbacks._bench_names", return_value=list(BENCHES))
        )
        # `all`'s human report is a survey built straight off the row producers `--json` reads
        # (one plain line per domain), never a delegate to the card-rendering functions below.
        harness.external_rows = stack.enter_context(patch(f"{LIST_MODULE}._external_certificate_rows"))
        harness.external_rows.return_value = []
        harness.bench_data = stack.enter_context(patch(f"{LIST_MODULE}._bench_certificate_data"))
        harness.bench_data.side_effect = lambda ctx, name: []
        # --standalone (not `all`) still renders the full card view for the external domains.
        harness.external = stack.enter_context(patch(f"{LIST_MODULE}._list_external_certificates"))
        harness.bench_listing = stack.enter_context(patch(f"{LIST_MODULE}._list_bench_certificates"))
        yield harness


def test_list_all_covers_the_external_domains_and_then_every_bench(listing):
    """INVERTED from `all=True` to the address: the selector sits where a bench name goes."""
    list_certificates(listing.ctx, address="all", standalone=False)

    listing.external_rows.assert_called_once()
    assert [c.args[1] for c in listing.bench_data.call_args_list] == BENCHES


def test_list_all_reports_external_domains_before_any_bench(listing):
    """Order is the contract here: an operator reading top to bottom sees the external survey
    before any bench's, without depending on two banner strings that no longer exist."""
    manager = MagicMock()
    manager.attach_mock(listing.external_rows, "external_rows")
    manager.attach_mock(listing.bench_data, "bench_data")

    list_certificates(listing.ctx, address="all", standalone=False)

    call_names = [c[0] for c in manager.mock_calls]
    assert call_names.index("external_rows") < call_names.index("bench_data")


def test_list_all_prints_one_plain_line_per_domain(listing):
    """The survey line is a copy-safe plain line, not a rendered card fact: no rich markup can
    ride along with a domain that gets copied out of the terminal."""
    listing.external_rows.return_value = [
        {"domain": "ext.example.com", "status": "issued", "days_until_expiry": 10, "renewal": "ok"}
    ]
    listing.bench_names.return_value = [BENCH]
    listing.bench_data.side_effect = lambda ctx, name: [
        {"domain": name, "status": "issued", "days_until_expiry": 5, "renewal": "due"}
    ]

    list_certificates(listing.ctx, address="all", standalone=False)

    raw = listing.raw()
    assert any("ext.example.com" in line for line in raw)
    assert any(BENCH in line for line in raw)
    assert not any("[fm." in line for line in raw)


def test_list_all_walks_the_same_registry_as_every_other_all(listing):
    """One registry for every `all`, the one the picker and shell completion offer, so what the
    shell suggests is what the address acts on. `list` used to walk its own compose-file backed
    registry instead, which disagreed with renew's on a half-created bench."""
    list_certificates(listing.ctx, address="all", standalone=False)

    listing.bench_names.assert_called_once_with()


def test_list_all_with_no_benches_still_lists_the_external_domains(listing):
    listing.bench_names.return_value = []

    list_certificates(listing.ctx, address="all", standalone=False)

    listing.external_rows.assert_called_once()
    assert "No benches found" in listing.printed()


def test_list_standalone_lists_the_external_domains_and_nothing_else(listing):
    """The other half of the split `all` makes visible: --standalone is a namespace, not a
    selector, so it must not pick up the benches `all` covers."""
    list_certificates(listing.ctx, address=None, standalone=True)

    listing.external.assert_called_once()
    listing.bench_listing.assert_not_called()
    listing.bench_names.assert_not_called()


def test_list_all_wins_over_standalone(listing):
    """`all` is the wider of the two, and it already includes the external domains."""
    list_certificates(listing.ctx, address="all", standalone=True)

    listing.external_rows.assert_called_once()
    assert [c.args[1] for c in listing.bench_data.call_args_list] == BENCHES


def test_list_refuses_a_domain_in_the_address(listing):
    """`fm ssl list bench/shop.example.com` reads like it filters, and it cannot: listing is
    per-bench and reports every certificate the bench holds."""
    listing.address("shop.example.com")

    with pytest.raises(typer.Exit) as exc:
        list_certificates(listing.ctx, address=BENCH, standalone=False)

    assert exc.value.exit_code == 2
    assert "takes a bench, not a single domain" in listing.errors()
    listing.bench_listing.assert_not_called()


def test_the_refusal_names_the_address_that_does_work(listing):
    listing.address("shop.example.com")

    with pytest.raises(typer.Exit):
        list_certificates(listing.ctx, address=BENCH, standalone=False)

    assert f"fmx ssl list {BENCH}" in listing.errors()


def test_list_all_reports_a_failing_bench_and_lists_the_rest(listing):
    """INVERTED. The baseline pinned no try/except in the loop at all, so one unreadable bench hid
    every bench after it from a command whose whole job is to report."""
    listing.bench_data.side_effect = [[], RuntimeError("beta is broken"), []]

    with pytest.raises(typer.Exit):
        list_certificates(listing.ctx, address="all", standalone=False)

    assert [c.args[1] for c in listing.bench_data.call_args_list] == BENCHES
    assert "beta is broken" in listing.errors()


def test_a_failing_bench_makes_the_listing_exit_nonzero(listing):
    """Same shape as `renew`, for the scripting reason rather than the reporting one: a caller that
    checks the exit code must not be told the report was complete when a bench is missing from it.
    The listing still reaches every other bench first, which is what separates this from aborting."""
    listing.bench_data.side_effect = [[], RuntimeError("beta is broken"), []]

    with pytest.raises(typer.Exit) as excinfo:
        list_certificates(listing.ctx, address="all", standalone=False)

    assert excinfo.value.exit_code == 1


def test_the_listing_exit_names_every_bench_it_could_not_read(listing):
    # One unreadable bench must not mask a second one: the summary is the only place the operator
    # sees them together, since each error was printed pages apart in the report above it.
    listing.bench_data.side_effect = [RuntimeError("alpha is broken"), [], RuntimeError("gamma is broken")]

    with pytest.raises(typer.Exit):
        list_certificates(listing.ctx, address="all", standalone=False)

    assert f"Could not list certificates for: {BENCHES[0]}, {BENCHES[2]}" in listing.errors()


def test_a_listing_where_every_bench_is_readable_exits_zero(listing):
    listing.bench_data.side_effect = [[], [], []]

    assert list_certificates(listing.ctx, address="all", standalone=False) is None


def test_survey_line_is_plain_and_never_reads_na():
    """A domain with no certificate and no expiry facts must never fall back to 'N/A'; the fact
    is omitted from the line entirely, the same rule a card follows."""
    row = {"domain": "a.example.com", "status": "not_issued", "days_until_expiry": None, "renewal": None}

    line = _survey_line(row, width=len(row["domain"]))

    assert line == "a.example.com  not issued"
    assert "N/A" not in line


# ------------------------------------------------- fm ssl list all -- structured data (`--json`)


@pytest.fixture
def structured_listing():
    """The `all` selector's JSON path calls `_external_certificate_rows` / `_bench_certificate_data`
    directly (not the human report functions `listing` above patches), so it needs its own doubles.
    """
    with ExitStack() as stack:
        harness = _Harness(stack, LIST_MODULE)
        harness.output.wants_structured_data = True
        harness.bench_names = stack.enter_context(
            patch("frappe_manager.utils.callbacks._bench_names", return_value=list(BENCHES))
        )
        harness.external_rows = stack.enter_context(patch(f"{LIST_MODULE}._external_certificate_rows"))
        harness.external_rows.return_value = []
        harness.bench_data = stack.enter_context(patch(f"{LIST_MODULE}._bench_certificate_data"))
        harness.bench_data.side_effect = lambda ctx, name: []
        yield harness


def test_list_all_structured_payload_is_one_document_keyed_by_bench_name_beside_one_external_list(
    structured_listing,
):
    """The chosen shape: `{"external": [...], "benches": {name: {"domains": [...], "error": null}}}`
    -- one coherent document a consumer reads, not six unrelated JSON events."""
    structured_listing.external_rows.return_value = [{"domain": "ext.example.com"}]
    structured_listing.bench_data.side_effect = lambda ctx, name: [{"domain": name}]

    list_certificates(structured_listing.ctx, address="all", standalone=False)

    payload = structured_listing.output.print_data.call_args.args[0]
    assert payload == {
        "external": [{"domain": "ext.example.com"}],
        "benches": {name: {"domains": [{"domain": name}], "error": None} for name in BENCHES},
    }


def test_list_all_structured_payload_never_calls_the_human_report_functions(structured_listing):
    with (
        patch(f"{LIST_MODULE}._list_external_certificates") as external_report,
        patch(f"{LIST_MODULE}._list_bench_certificates") as bench_report,
    ):
        list_certificates(structured_listing.ctx, address="all", standalone=False)

    external_report.assert_not_called()
    bench_report.assert_not_called()


def test_list_all_structured_payload_records_a_failing_bench_by_name_with_empty_domains(structured_listing):
    structured_listing.bench_data.side_effect = [
        [{"domain": BENCHES[0]}],
        RuntimeError("beta is broken"),
        [{"domain": BENCHES[2]}],
    ]

    with pytest.raises(typer.Exit) as exc:
        list_certificates(structured_listing.ctx, address="all", standalone=False)

    assert exc.value.exit_code == 1
    payload = structured_listing.output.print_data.call_args.args[0]
    assert payload["benches"][BENCHES[1]] == {"domains": [], "error": "beta is broken"}
    assert payload["benches"][BENCHES[0]]["error"] is None
    assert payload["benches"][BENCHES[2]]["error"] is None


def test_list_all_structured_payload_exits_zero_when_every_bench_is_readable(structured_listing):
    assert list_certificates(structured_listing.ctx, address="all", standalone=False) is None


# -------------------------------------------------------------------------------- fm ssl renew all


@pytest.fixture
def renewing():
    with ExitStack() as stack:
        harness = _Harness(stack, RENEW_MODULE)
        harness.Bench = stack.enter_context(patch(f"{RENEW_MODULE}.Bench"))
        harness.benches = {name: MagicMock(name=f"bench:{name}") for name in BENCHES}
        harness.Bench.get_object.side_effect = lambda name, *a, **k: harness.benches[name]
        # The real `resolve_bench_targets` runs, so `all` expanding to the registry (and a named
        # bench NOT expanding) is the code under test rather than a stub.
        stack.enter_context(patch("frappe_manager.utils.callbacks._bench_names", return_value=list(BENCHES)))
        stack.enter_context(patch(f"{RENEW_MODULE}.spinner"))
        harness.external_all = stack.enter_context(patch(f"{RENEW_MODULE}._renew_all_external_certificates"))
        yield harness


def _renew_all(harness, **kwargs):
    kwargs.setdefault("standalone", False)
    kwargs.setdefault("test_ca", False)
    kwargs.setdefault("force", False)
    return renew(harness.ctx, address="all", **kwargs)


def _renewed(harness) -> list[str]:
    return [name for name, bench in harness.benches.items() if bench.ssl.renew_all_certificates.called]


def test_renew_all_renews_every_bench_in_the_registry(renewing):
    """INVERTED from `all=True` to the address."""
    _renew_all(renewing)

    assert _renewed(renewing) == BENCHES


def test_renew_all_asks_each_bench_for_all_of_its_certificates(renewing):
    """With no domain in the address, the per-bench call is the bulk one, not a loop over
    domains."""
    _renew_all(renewing)

    for bench in renewing.benches.values():
        bench.ssl.renew_all_certificates.assert_called_once_with(test_ca=False, force=False)


def test_renew_all_carries_test_ca_and_force_to_every_bench(renewing):
    _renew_all(renewing, test_ca=True, force=True)

    for bench in renewing.benches.values():
        bench.ssl.renew_all_certificates.assert_called_once_with(test_ca=True, force=True)


def test_renew_of_one_bench_stays_on_that_bench(renewing):
    """The selector has to select: naming a bench must not expand to the registry now that the
    same positional carries both."""
    renew(renewing.ctx, address=BENCH, standalone=False, test_ca=False, force=False)

    assert _renewed(renewing) == [BENCH]


def test_renew_of_one_bench_reports_failure_when_the_link_fails(renewing):
    """A certificate that renewed but could not be relinked must not look like success: the
    command exits 1 instead of claiming the bench renewed clean."""
    renewing.benches[BENCH].ssl.renew_all_certificates.return_value = False

    with pytest.raises(typer.Exit) as exc:
        renew(renewing.ctx, address=BENCH, standalone=False, test_ca=False, force=False)

    assert exc.value.exit_code == 1


def test_renew_of_one_domain_reports_failure_when_the_link_fails(renewing):
    """A single-domain renewal that could not relink the certificate must exit 1 and must not
    also print its own success line on top of the manager's own warning."""
    renewing.address("shop.example.com")
    bench = renewing.benches[BENCH]
    bench.certificate_manager.certificates = [SimpleNamespace(domain="shop.example.com")]
    bench.ssl.renew_certificate.return_value = False

    with pytest.raises(typer.Exit) as exc:
        renew(renewing.ctx, address=BENCH, standalone=False, test_ca=False, force=False)

    assert exc.value.exit_code == 1
    bench.ssl.renew_certificate.assert_called_once_with("shop.example.com", test_ca=False, force=False)
    assert not renewing.output.effect.called


def test_a_certificate_not_due_is_reported_and_the_next_bench_still_runs(renewing):
    not_due = SSLCertificateNotDueForRenewalError("beta.localhost", datetime.now(UTC) + timedelta(days=30))
    renewing.benches["beta.localhost"].ssl.renew_all_certificates.side_effect = not_due

    _renew_all(renewing)

    assert renewing.benches["gamma.localhost"].ssl.renew_all_certificates.called
    assert renewing.output.warning.called


def test_a_certificate_not_due_is_not_a_failure(renewing):
    """Nothing was wrong, so the run must still succeed: exiting 1 here would make a cron entry
    that renews nothing on most days look permanently broken."""
    not_due = SSLCertificateNotDueForRenewalError("beta.localhost", datetime.now(UTC) + timedelta(days=30))
    renewing.benches["beta.localhost"].ssl.renew_all_certificates.side_effect = not_due

    _renew_all(renewing)

    assert not renewing.output.display_error.called


def test_a_certificate_not_issued_is_also_tolerated(renewing):
    renewing.benches["beta.localhost"].ssl.renew_all_certificates.side_effect = BenchSSLCertificateNotIssued(
        "beta.localhost"
    )

    _renew_all(renewing)

    assert renewing.benches["gamma.localhost"].ssl.renew_all_certificates.called


def test_any_other_failure_is_reported_and_the_walk_continues(renewing):
    """INVERTED. The baseline pinned the first unexpected failure aborting the whole run, which on
    a scheduled renewal meant every bench after the broken one silently went unrenewed until a
    certificate expired."""
    renewing.benches["beta.localhost"].ssl.renew_all_certificates.side_effect = RuntimeError("acme exploded")

    with pytest.raises(typer.Exit) as exc:
        _renew_all(renewing)

    assert exc.value.exit_code == 1
    assert _renewed(renewing) == BENCHES
    assert "acme exploded" in renewing.errors()


def test_a_bench_that_will_not_load_is_reported_and_skipped(renewing):
    """INVERTED. `Bench.get_object` used to be called OUTSIDE the try, so a bench whose config will
    not parse escaped as itself and took every remaining bench with it. It is now the same
    report-and-continue path as any other failure."""

    def get_object(name, *a, **k):
        if name == "beta.localhost":
            raise RuntimeError("bench_config.toml is unreadable")
        return renewing.benches[name]

    renewing.Bench.get_object.side_effect = get_object

    with pytest.raises(typer.Exit) as exc:
        _renew_all(renewing)

    assert exc.value.exit_code == 1
    assert renewing.benches["gamma.localhost"].ssl.renew_all_certificates.called
    assert "unreadable" in renewing.errors()


def test_the_exit_names_every_bench_that_failed(renewing):
    """A run over the whole registry is only actionable if it says which benches to go and look
    at, and one failure must not mask a later one."""
    renewing.benches["alpha.localhost"].ssl.renew_all_certificates.side_effect = RuntimeError("acme exploded")
    renewing.benches["gamma.localhost"].ssl.renew_all_certificates.side_effect = RuntimeError("dns timed out")

    with pytest.raises(typer.Exit):
        _renew_all(renewing)

    summary = renewing.output.display_error.call_args.args[0]
    assert summary.startswith("Renewal failed for: alpha.localhost, gamma.localhost.")


def test_a_run_where_every_bench_succeeds_does_not_exit_nonzero(renewing):
    _renew_all(renewing)

    assert not renewing.output.display_error.called


def test_renew_all_reports_an_unfinished_add_without_skipping_the_benchs_real_certificates(renewing):
    """B28: a kill mid-`fmx ssl add` can leave a certificate live with no `[[ssl.certificates]]`
    entry; `renew_all_certificates` below only ever sees recorded certificates, so without this
    check it renews those, reports success, and never even looks at the unrecorded one."""
    renewing.benches[BENCH].bench_config.ssl_pending = {
        "shop.example.com": SimpleNamespace(action="add"),
    }

    with pytest.raises(typer.Exit) as exc:
        _renew_all(renewing)

    assert exc.value.exit_code == 1
    errors = renewing.errors()
    assert f"SSL add for shop.example.com on {BENCH} did not finish" in errors
    assert f"fmx ssl add {BENCH}/shop.example.com" in errors
    assert f"fmx ssl remove {BENCH}/shop.example.com" in errors
    # The bench's real, recorded certificates still renew; the unfinished add does not block them.
    renewing.benches[BENCH].ssl.renew_all_certificates.assert_called_once_with(test_ca=False, force=False)


def test_renew_all_does_not_flag_a_pending_remove(renewing):
    """A pending REMOVE keeps its certificate recorded until the removal's own save lands, so
    `renew_all_certificates` already sees and acts on it -- no separate check is needed here."""
    renewing.benches[BENCH].bench_config.ssl_pending = {
        "shop.example.com": SimpleNamespace(action="remove"),
    }

    _renew_all(renewing)

    assert not renewing.output.display_error.called


def test_renew_all_does_not_double_count_a_bench_whose_only_ssl_work_is_an_unfinished_add(renewing):
    """P3: the unfinished-add check already puts this bench in `failed`; if
    `renew_all_certificates` ITSELF then raises, the generic handler must not append the same
    bench a second time, or the summary double-counts it as 'BENCH, BENCH'."""
    renewing.benches[BENCH].bench_config.ssl_pending = {
        "shop.example.com": SimpleNamespace(action="add"),
    }
    renewing.benches[BENCH].ssl.renew_all_certificates.side_effect = RuntimeError("acme exploded")

    with pytest.raises(typer.Exit) as exc:
        _renew_all(renewing)

    assert exc.value.exit_code == 1
    summary = renewing.output.display_error.call_args.args[0]
    assert summary.startswith(f"Renewal failed for: {BENCH}.")
    assert summary.count(BENCH) == 1


def test_renew_all_standalone_renews_every_external_domain(renewing):
    """--standalone is the other namespace, so `all` there means every external domain and no
    bench is touched at all."""
    renew(renewing.ctx, address="all", standalone=True, test_ca=True, force=True)

    renewing.external_all.assert_called_once_with(renewing.ctx, True, True)
    assert _renewed(renewing) == []


# ------------------------------------------------------------- fm ssl add / remove, and BENCH/all


@pytest.fixture
def bench_domains():
    """`_resolve_domains` runs for real; only the bench it loads is a mock.

    The output handler refuses to prompt, which is what a test process, a script and cron all are.
    `add` and `remove` offer the bench's domains when there IS a terminal, so without one their
    refusal is the behaviour under test rather than an accident of a mock answering for them.
    """
    with ExitStack() as stack:
        bench = MagicMock(name="bench")
        bench.bench_config.domains = list(DOMAINS)
        # `remove BENCH/all` acts on the certificates a bench HOLDS, not every hostname it serves,
        # so the double has to say which those are. Every domain certified by default; a test that
        # cares narrows it.
        bench.certificate_manager.certificates = [SimpleNamespace(domain=d) for d in DOMAINS]
        handler = MagicMock()
        handler.prompt_fuzzy.side_effect = EOFError("not a terminal")
        stack.enter_context(patch(f"{BENCH_HELPERS}.Bench")).get_object.return_value = bench
        stack.enter_context(patch(f"{BENCH_HELPERS}.get_output_handler", return_value=handler))
        yield bench


@pytest.fixture
def adding(bench_domains):
    with ExitStack() as stack:
        harness = _Harness(stack, ADD_MODULE)
        harness.issue = stack.enter_context(patch(f"{ADD_MODULE}._add_bench_certificate"))
        yield harness


@pytest.fixture
def removing(bench_domains):
    with ExitStack() as stack:
        harness = _Harness(stack, REMOVE_MODULE)
        harness.delete = stack.enter_context(patch(f"{REMOVE_MODULE}._remove_bench_certificate"))
        yield harness


def test_add_refuses_a_bare_all(adding):
    """Issuing for every domain of every bench can cross Let's Encrypt's rate limit in one
    command, so the wide selector is refused where the narrow one is not."""
    with pytest.raises(typer.Exit) as exc:
        add_certificate(adding.ctx, address="all")

    assert exc.value.exit_code == 2
    assert "'all' is not accepted here" in adding.errors()
    adding.issue.assert_not_called()


def test_the_add_refusal_points_at_the_per_bench_form(adding):
    with pytest.raises(typer.Exit):
        add_certificate(adding.ctx, address="all")

    assert "BENCH/all" in adding.errors()


def test_remove_refuses_a_bare_all(removing):
    """Every certificate of every bench back to plain HTTP in one command is a blast radius, not a
    convenience."""
    with pytest.raises(typer.Exit) as exc:
        remove_certificate(removing.ctx, address="all")

    assert exc.value.exit_code == 2
    assert "'all' is not accepted here" in removing.errors()
    removing.delete.assert_not_called()


def test_the_remove_refusal_points_at_the_per_bench_form(removing):
    with pytest.raises(typer.Exit):
        remove_certificate(removing.ctx, address="all")

    assert "BENCH/all" in removing.errors()


def test_add_fans_a_bench_slash_all_over_every_domain_the_bench_serves(adding):
    adding.address("all")

    add_certificate(adding.ctx, address=BENCH)

    assert [c.args[2] for c in adding.issue.call_args_list] == DOMAINS
    assert {c.args[1] for c in adding.issue.call_args_list} == {BENCH}


def test_add_of_one_domain_issues_exactly_that_one(adding):
    """The narrow address must not be widened by the same code path: `_resolve_domains` returns the
    domain as given so the bench's own check can still report an unknown one."""
    adding.address("shop.example.com")

    add_certificate(adding.ctx, address=BENCH)

    assert [c.args[2] for c in adding.issue.call_args_list] == ["shop.example.com"]


def test_remove_fans_a_bench_slash_all_over_every_domain_the_bench_serves(removing):
    removing.address("all")

    remove_certificate(removing.ctx, address=BENCH, yes=True)

    assert [c.args[2] for c in removing.delete.call_args_list] == DOMAINS
    assert {c.args[1] for c in removing.delete.call_args_list} == {BENCH}


def test_remove_all_skips_domains_that_hold_no_certificate(removing, bench_domains):
    """Alias domains usually hold no certificate of their own, so expanding `all` over every
    hostname aborted at the first of them with `Certificate not found` -- after deleting the ones
    before it and leaving the ones after, order-dependently. `remove --help` already promised
    "every certificate the bench holds"."""
    bench_domains.certificate_manager.certificates = [SimpleNamespace(domain=DOMAINS[0])]
    removing.address("all")

    remove_certificate(removing.ctx, address=BENCH, yes=True)

    assert [c.args[2] for c in removing.delete.call_args_list] == [DOMAINS[0]]


def test_remove_all_on_a_bench_with_no_certificates_says_so_instead_of_failing(removing, bench_domains):
    """Nothing to remove is not a failure; it is the state the command asks for."""
    bench_domains.certificate_manager.certificates = []
    removing.address("all")

    remove_certificate(removing.ctx, address=BENCH, yes=True)

    removing.delete.assert_not_called()
    assert "no SSL certificates" in removing.printed()


def test_remove_of_one_domain_deletes_exactly_that_one(removing):
    removing.address("shop.example.com")

    remove_certificate(removing.ctx, address=BENCH, yes=True)

    assert [c.args[2] for c in removing.delete.call_args_list] == ["shop.example.com"]


def test_add_without_a_domain_refuses_rather_than_guessing(adding):
    """A bench name alone is not an address for `add`: it could only mean `BENCH/all`, which is the
    thing the operator has to ask for explicitly."""
    with pytest.raises(AddressRefusalError) as exc:
        add_certificate(adding.ctx, address=BENCH)

    assert exc.value.exit_code == 2
    assert "BENCH/DOMAIN" in str(exc.value)
    adding.issue.assert_not_called()


def test_remove_without_a_domain_refuses_rather_than_guessing(removing):
    with pytest.raises(typer.Exit) as exc:
        remove_certificate(removing.ctx, address=BENCH, yes=True)

    assert exc.value.exit_code == 2
    assert "BENCH/DOMAIN" in removing.errors()
    removing.delete.assert_not_called()


# ----------------------------------------------- the missing domain, offered when there is a terminal


@pytest.fixture
def picks_domain(bench_domains):
    """The same benches, with a terminal that answers the domain prompt with the first domain."""
    with patch(f"{BENCH_HELPERS}.get_output_handler") as handler:
        handler.return_value.prompt_fuzzy.return_value = f"{BENCH}/{DOMAINS[0]}"
        yield handler.return_value.prompt_fuzzy


def test_add_offers_the_benchs_domains_instead_of_refusing(adding, picks_domain):
    """The refusal above is for a script. Interactively the bench picker used to run and then the
    command declined the bench it produced, so the operator answered a menu to be handed an error."""
    add_certificate(adding.ctx, address=BENCH)

    assert picks_domain.called
    offered = list(picks_domain.call_args.kwargs["choices"])
    assert offered == [f"{BENCH}/{d}" for d in sorted(DOMAINS)] + [f"{BENCH}/{RESERVED_BENCH_NAME}"]
    assert [c.args[2] for c in adding.issue.call_args_list] == [DOMAINS[0]]


def test_remove_offers_the_benchs_domains_instead_of_refusing(removing, picks_domain):
    remove_certificate(removing.ctx, address=BENCH)

    assert picks_domain.called
    assert [c.args[2] for c in removing.delete.call_args_list] == [DOMAINS[0]]


def test_the_offer_never_widens_the_blast_radius_to_every_bench(adding, picks_domain):
    """A bare `all` stays refused with a terminal present: the picker fills in the DOMAIN half of one
    named bench, and never turns an address the operator did not give into a fleet-wide operation."""
    with pytest.raises(typer.Exit) as exc:
        add_certificate(adding.ctx, address=RESERVED_BENCH_NAME)

    assert exc.value.exit_code == 2
    assert not picks_domain.called
    adding.issue.assert_not_called()
