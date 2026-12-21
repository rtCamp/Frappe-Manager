"""`fm create` must refuse a bench name whose directory already exists.

Nothing further down the create path checks: `_phase1_prepare_structure` opens with
`bench.path.mkdir(parents=True, exist_ok=True)` and then rewrites `docker-compose.yml`
unconditionally, and `_handle_creation_failure` offers to remove the directory it just clobbered.
The only other gate is `validate_domains_unique`, which is a *domain* check and is switched off by
`--allow-domain-conflicts` (or by `validation.enforce_domain_uniqueness = false`), so it cannot
stand in for a directory guard.

The guard therefore has to be the parse-time argument callback, and these tests pin it there: it
must fire before the body constructs anything, and it must fire independently of
`--allow-domain-conflicts`.
"""

from unittest.mock import MagicMock, patch

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.create import create
from frappe_manager.site_manager.domain_conflict import DomainConflict, DomainConflictError

runner = CliRunner()


@pytest.fixture
def benches(tmp_path):
    """Bench root containing one existing bench, and nothing else."""
    root = tmp_path / "sites"
    (root / "existing.localhost").mkdir(parents=True)
    with patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", root):
        yield root


@pytest.fixture
def cli():
    test_app = typer.Typer()
    test_app.command("create")(create)
    return test_app


def _invoke(cli, args):
    """Invoke with a context object, so a name that passes the guard reaches the body."""
    with patch("frappe_manager.commands.create.BenchService") as bench_service_cls:
        result = runner.invoke(
            cli,
            args,
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )
    return result, bench_service_cls


def _said(result) -> str:
    """The output with rich's line breaks removed.

    Rich reflows a panel to the terminal width, so a refusal that reads "already exists" on one
    machine is split across two lines on another. Asserting on the raw output makes a test hostage
    to the LENGTH of unrelated strings: these three broke when the `create` metavar grew from
    `BENCHNAME` to `BENCH(/SITE)` and pushed "exists" onto the next line.

    The panel's box-drawing characters go too, because they sit BETWEEN the words a wrap split.
    """
    text = (result.output or "").translate({ord(c): " " for c in "\u2502\u2500\u256d\u256e\u2570\u256f"})
    return " ".join(text.split())


def test_existing_bench_directory_aborts_create(cli, benches):
    result, bench_service_cls = _invoke(cli, ["existing.localhost"])

    assert result.exit_code != 0
    assert "already exists" in _said(result)
    # The abort happens before the body builds anything, so nothing can be overwritten.
    assert bench_service_cls.called is False


def test_a_duplicate_create_exits_with_the_usage_error_code(cli, benches):
    """C3: the guard raises inside the argument callback as `typer.BadParameter`, which click
    maps to exit code 2 -- the code a caller scripting around fmx branches on to tell "this bench
    name is taken" apart from a failure inside the command body (exit 1)."""
    result, _ = _invoke(cli, ["existing.localhost"])

    assert result.exit_code == 2


def test_allow_domain_conflicts_does_not_disable_the_directory_guard(cli, benches):
    """`--allow-domain-conflicts` is a domain-only override; it must not license an overwrite."""
    result, bench_service_cls = _invoke(cli, ["existing.localhost", "--allow-domain-conflicts"])

    assert result.exit_code != 0
    assert "already exists" in _said(result)
    assert bench_service_cls.called is False
    assert bench_service_cls.return_value.create_bench.called is False


def test_bare_name_is_normalised_before_the_existence_check(cli, benches):
    """The callback validates first, so `existing` resolves to `existing.localhost` and is caught."""
    result, bench_service_cls = _invoke(cli, ["existing"])

    assert result.exit_code != 0
    assert "already exists" in _said(result)
    assert bench_service_cls.called is False


def test_a_free_bench_name_passes_the_guard_into_the_body(cli, benches):
    """Negative control: the guard is directory-specific, not a blanket refusal."""
    result, bench_service_cls = _invoke(cli, ["fresh.localhost"])

    assert "already exists" not in _said(result)
    # The body's first act is constructing BenchService, so this proves the guard let the name past.
    assert bench_service_cls.called is True


# ----------------------------------- site-scoped flags on a path that would discard them


"""Two invocations used to exit 0 having thrown the operator's flag away.

`--bench-only` skips `record_site`, so an entire external database was accepted and the bench came
up on the mariadb container instead: working, and pointed at the wrong server. `--bench-only`
beside a `BENCH/SITE` address is a contradiction that was resolved by ignoring the flag.

Silence is the bug in each case. A refusal that names the flags is the fix, and it has to name them:
"invalid combination" leaves the operator to guess which of eleven database flags was the problem.

`fm create BENCH/SITE` itself now HONOURS every database flag (`_add_site_to_bench` wires them
through `_resolve_external_options`, same as the bench-create path); only `--attach-existing-site`
is refused there, below, for the narrower reason that attach binds its site as the bench default.
"""


def test_bench_only_refuses_the_database_it_would_discard(cli, benches):
    result, bench_service_cls = _invoke(cli, ["fresh", "--bench-only", "--db-host", "h", "--db-name", "n"])

    assert result.exit_code != 0
    said = _said(result)
    assert "--db-host" in said
    assert "--db-name" in said
    assert "nothing to apply" in said
    assert bench_service_cls.called is False


def test_bench_only_refuses_aliases_it_would_discard(cli, benches):
    result, _ = _invoke(cli, ["fresh", "--bench-only", "--alias-domains", "x.example.com"])

    assert result.exit_code != 0
    assert "--alias-domains" in _said(result)


def test_bench_only_points_at_the_command_that_takes_those_flags(cli, benches):
    """The flags are not wrong, the path is: they belong to the invocation that creates a site."""
    result, _ = _invoke(cli, ["fresh", "--bench-only", "--db-host", "h"])

    assert "fmx create BENCH/SITE" in _said(result)


# ------------------------------------------- add-site path checks domain uniqueness


def _invoke_site_add(cli, args, conflict: bool):
    """Reach the `added_site` branch with the uniqueness validator stubbed at create's seam."""
    from frappe_manager.site_manager.domain_conflict import DomainConflict, DomainConflictError

    validator = MagicMock()
    if conflict:
        validator.side_effect = DomainConflictError(
            [DomainConflict("new.example.com", owner_bench="other", owner_site="new.example.com")]
        )
    with (
        patch("frappe_manager.commands.create.validate_domains_unique", validator),
        patch("frappe_manager.commands.create._add_site_to_bench") as add_site,
    ):
        result = runner.invoke(
            cli,
            args,
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )
    return result, validator, add_site


def test_an_added_site_colliding_with_another_bench_is_refused(cli, benches):
    """The bench-creation path always checked; the add-site branch returned before the check, so a
    collision succeeded silently and --allow-domain-conflicts was inert here."""
    result, _, add_site = _invoke_site_add(cli, ["existing.localhost/new.example.com"], conflict=True)

    assert result.exit_code == 1
    assert "bench 'other'" in _said(result)
    assert "--allow-domain-conflicts" in _said(result)
    add_site.assert_not_called()


def test_allow_domain_conflicts_skips_the_add_site_check(cli, benches):
    result, validator, add_site = _invoke_site_add(
        cli, ["existing.localhost/new.example.com", "--allow-domain-conflicts"], conflict=False
    )

    assert validator.call_args.kwargs["skip_check"] is True
    add_site.assert_called_once()


def test_the_added_sites_aliases_are_part_of_the_uniqueness_check(cli, benches):
    result, validator, _ = _invoke_site_add(
        cli, ["existing.localhost/new.example.com", "--alias-domains", "www.example.com"], conflict=False
    )

    checked = validator.call_args.args[0]
    assert "new.example.com" in checked
    assert "www.example.com" in checked
    assert validator.call_args.kwargs["exclude_bench"] == "existing.localhost"


def test_bench_only_alone_is_still_the_supported_way_to_make_an_empty_bench(cli, benches):
    """The control. A guard that refuses `--bench-only` outright would break the documented flow."""
    result, bench_service_cls = _invoke(cli, ["fresh", "--bench-only"])

    assert "nothing to apply" not in _said(result)
    assert bench_service_cls.called is True


def test_a_default_valued_flag_does_not_trip_the_guard(cli, benches):
    """`--db-port` defaults to 3306, so a source check rather than a truthiness check is required:
    reading the VALUE would refuse every `--bench-only` create ever run."""
    result, bench_service_cls = _invoke(cli, ["fresh", "--bench-only"])

    assert "--db-port" not in _said(result)
    assert bench_service_cls.called is True


def test_naming_a_site_and_saying_no_site_is_refused(cli, benches):
    """`--bench-only` used to win silently, so the site in the address was never created."""
    result, _ = _invoke(cli, ["existing/second.example.com", "--bench-only"])

    assert result.exit_code != 0
    said = _said(result)
    assert "names a site to create" in said
    assert "--bench-only" in said


def test_adding_a_site_with_a_managed_engine_is_honoured(cli, benches):
    """`_add_site_to_bench` now takes `database`/`credentials`, wired through
    `_resolve_external_options` exactly like the bench-create path: no longer refused."""
    with patch("frappe_manager.commands.create._add_site_to_bench") as add_site:
        result = runner.invoke(
            cli,
            ["existing/second.example.com", "--db-type", "postgres"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )

    assert result.exit_code == 0, _said(result)
    add_site.assert_called_once()
    database = add_site.call_args.kwargs["database"]
    assert database.type.value == "postgres"
    assert database.external is False


def test_adding_a_site_with_an_external_database_is_honoured(cli, benches):
    with patch("frappe_manager.commands.create._add_site_to_bench") as add_site:
        result = runner.invoke(
            cli,
            [
                "existing/second.example.com",
                "--db-host",
                "db.example.com",
                "--db-name",
                "shop_db",
                "--db-admin-user",
                "root",
                "--db-admin-password",
                "secret",
            ],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )

    assert result.exit_code == 0, _said(result)
    add_site.assert_called_once()
    database = add_site.call_args.kwargs["database"]
    credentials = add_site.call_args.kwargs["credentials"]
    assert database.host == "db.example.com"
    assert database.name == "shop_db"
    assert credentials.db_admin_user == "root"
    assert credentials.db_admin_password == "secret"


def test_adding_a_site_refuses_attach_existing_site(cli, benches):
    """Attach records its site as the bench's default and skips its own app install, both of which
    only make sense for a bench's first site; refused outright rather than silently ignored."""
    result, _ = _invoke(
        cli,
        [
            "existing/second.example.com",
            "--db-host",
            "db.example.com",
            "--db-name",
            "shop_db",
            "--attach-existing-site",
        ],
    )

    assert result.exit_code == 2
    assert "--attach-existing-site" in _said(result)


def test_adding_a_site_still_takes_the_aliases_it_does_forward(cli, benches):
    """`--alias-domains` is forwarded to `_add_site_to_bench` just like every database flag now
    is; this pins that it is still never refused."""
    result, _ = _invoke(cli, ["existing/second.example.com", "--alias-domains", "x.example.com"])

    assert "--alias-domains" not in _said(result)


def test_repeating_alias_domains_keeps_every_one(cli, benches):
    """The metavar is DOMAIN..., which in fmx's catalogue means repeatable. A second occurrence
    used to REPLACE the first silently, so a bench created with two of them served one domain."""
    with patch("frappe_manager.commands.create._add_site_to_bench") as add_site:
        _invoke(
            cli,
            [
                "existing/second.example.com",
                "--alias-domains",
                "a.example.com",
                "--alias-domains",
                "b.example.com,c.example.com",
            ],
        )

    assert add_site.call_args.kwargs["alias_domains"] == ["a.example.com", "b.example.com", "c.example.com"]


# ----------------------------------- the BENCH/SITE dispatch itself


def test_an_address_with_a_site_part_reaches_the_add_site_path(cli, benches):
    """The dispatch, not just the guards around it.

    `fm create BENCH/SITE` raised `TypeError: _add_site_to_bench() got an unexpected keyword
    argument 'address'` for real, on a real bench, and 4618 tests did not notice: every test that
    touched this path stopped at a guard that refuses BEFORE the call, so the call itself was never
    made. The command's parameter was renamed to `address` and the rename swept this keyword with
    it, while the helper's own parameter stayed `benchname`.

    Asserting the keyword the helper actually declares is what makes a rename fail here rather than
    at the operator's terminal.
    """
    with patch("frappe_manager.commands.create._add_site_to_bench") as add_site:
        result = runner.invoke(
            cli,
            ["existing/second.example.com"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )

    assert result.exit_code == 0, _said(result)
    add_site.assert_called_once()
    # `existing` resolves to the bench DIRECTORY, which the legacy `.localhost` fallback finds.
    assert add_site.call_args.kwargs["benchname"] == "existing.localhost"
    assert add_site.call_args.kwargs["site"] == "second.example.com"


def test_the_add_site_call_matches_the_helpers_signature(cli, benches):
    """A rename that leaves the call and the definition disagreeing is invisible to a mock that
    accepts anything, so the recorded call is bound against the REAL signature."""
    import inspect

    from frappe_manager.commands.create import _add_site_to_bench

    with patch("frappe_manager.commands.create._add_site_to_bench") as add_site:
        runner.invoke(
            cli,
            ["existing/second.example.com"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )

    # Raises TypeError if the keywords the caller passes are not the ones the helper declares.
    inspect.signature(_add_site_to_bench).bind(**add_site.call_args.kwargs)


# ----------------------------------- the fresh-bench config call itself


def test_a_fresh_bench_reaches_the_config_builder_with_the_typed_name(cli, benches):
    """The other half of the rename sweep that hit `_add_site_to_bench`.

    `fm create BENCH` raised `TypeError: bench_config_from_inputs() got an unexpected keyword
    argument 'address'` for the same reason: the command's parameter became `address` and the
    rename swept this call's keyword, while the callee's parameter stayed `benchname`. The
    docstring on `bench_config_from_inputs` promises it is the one seam between the CLI and
    `create_bench`, but every test entered at the seam directly with correct kwargs, so the
    caller's side of it was never exercised.
    """
    with patch("frappe_manager.commands.create.bench_config_from_inputs") as from_inputs:
        from_inputs.return_value = (MagicMock(), False)
        runner.invoke(
            cli,
            ["fresh.localhost"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )

    from_inputs.assert_called_once()
    # The callback returns the bare bench name; that is what the config builder names the bench.
    assert from_inputs.call_args.kwargs["benchname"] == "fresh.localhost"


def test_the_config_builder_call_matches_the_callees_signature(cli, benches):
    """A mock accepts any keyword, so the recorded call is bound against the REAL signature: this
    is what makes a rename on either side fail here rather than at the operator's terminal."""
    import inspect

    from frappe_manager.commands.create import bench_config_from_inputs

    with patch("frappe_manager.commands.create.bench_config_from_inputs") as from_inputs:
        from_inputs.return_value = (MagicMock(), False)
        runner.invoke(
            cli,
            ["fresh.localhost"],
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )

    # Raises TypeError if the keywords the caller passes are not the ones the callee declares.
    inspect.signature(bench_config_from_inputs).bind(**from_inputs.call_args.kwargs)


# ----------------------------------- C5: a FRESH create's own domain-conflict check
# (create.py:1543-1560), distinct from the add-site branch's check above it in this file.


def _fresh_bench_config(domains: list[str]) -> MagicMock:
    """A `bench_config_from_inputs` stand-in real enough to clear everything between the
    domain-conflict check and the call into `BenchService.create_bench`."""
    bench_config = MagicMock(name="BenchConfig")
    bench_config.domains = domains
    bench_config.sites = {}
    bench_config.get_database_config.return_value = None
    bench_config.get_telemetry_config.return_value = None
    bench_config.apps_from = None
    return bench_config


def _invoke_fresh_create(cli, args, *, conflict: bool):
    """`fmx create <new> --alias-domains <existing>`, with the real domain-conflict check live
    and only its result (`validate_domains_unique`) stubbed at create's own seam."""
    conflict_error = DomainConflictError(
        [DomainConflict(domain="one.localhost", owner_bench="one.localhost", owner_site="one.localhost")]
    )
    with (
        patch("frappe_manager.commands.create.BenchService") as bench_service_cls,
        patch("frappe_manager.commands.create.bench_config_from_inputs") as from_inputs,
        patch("frappe_manager.commands.create.validate_domains_unique") as validate,
    ):
        from_inputs.return_value = (_fresh_bench_config(["two.localhost", "one.localhost"]), False)
        if conflict:
            validate.side_effect = conflict_error
        result = runner.invoke(
            cli,
            args,
            obj={"services": MagicMock(), "verbose": False, "fm_config_manager": MagicMock()},
        )
    return result, bench_service_cls, conflict_error


def test_a_fresh_create_is_refused_by_a_domain_another_bench_already_serves(cli, benches):
    result, bench_service_cls, conflict_error = _invoke_fresh_create(
        cli, ["two.localhost", "--alias-domains", "one.localhost"], conflict=True
    )

    assert result.exit_code == 1
    assert "onflict" in _said(result)
    assert "--allow-domain-conflicts" in _said(result)
    bench_service_cls.return_value.create_bench.assert_not_called()


def test_allow_domain_conflicts_permits_the_same_fresh_create(cli, benches):
    """Negative control: the override that is inert in `test_an_accepted_conflict_still_warns`
    (that one is the add-site branch) must still work on the OTHER branch it also guards."""
    result, bench_service_cls, _ = _invoke_fresh_create(
        cli,
        ["two.localhost", "--alias-domains", "one.localhost", "--allow-domain-conflicts"],
        conflict=True,
    )

    assert result.exit_code == 0, result.output
    bench_service_cls.return_value.create_bench.assert_called_once()


# ----------------------------------- --apps repo preflight (C4/C7): refuses before any write,
# and surfaces whichever message the shared preflight produced, unmodified.


def _apps_preflight_result(message: str):
    from frappe_manager.site_manager.bench_config import AppBatchValidationResult, AppValidationResult

    return AppBatchValidationResult(
        results=[
            AppValidationResult(
                app_name="erpnext",
                repo="e2ec4-missing-org/e2ec4-does-not-exist-xyz",
                ref=None,
                success=False,
                auth_method=None,
                validated_url=None,
                error_message=message,
            ),
        ],
    )


def test_create_refuses_apps_before_any_write_on_a_missing_or_private_repo(cli, benches):
    """C4/C7: a repo GitHub answers 401 for either way (missing or private) gets the shared
    auth block, surfaced exactly as the preflight built it, and nothing is created."""
    message = (
        "erpnext (e2ec4-missing-org/e2ec4-does-not-exist-xyz): Could not access repository\n"
        "   • HTTPS: refused (The requested URL returned error: 401)\n"
        "   💡 GitHub answers the same for a missing and a private repository: "
        "check the name, or use --github-token / an SSH key"
    )
    with patch(
        "frappe_manager.site_manager.bench_config.AppConfig.validate_repos_batch",
        classmethod(lambda cls, apps, token, max_workers=10: _apps_preflight_result(message)),
    ):
        result, bench_service_cls = _invoke(cli, ["fresh", "--apps", "e2ec4-missing-org/e2ec4-does-not-exist-xyz"])

    assert result.exit_code == 1
    assert "Could not access repository" in _said(result)
    assert "GitHub answers the same for a missing and a private repository" in _said(result)
    assert bench_service_cls.return_value.create_bench.called is False


def test_create_refuses_apps_with_a_distinct_message_for_an_unreachable_host(cli, benches):
    """C7: a truly unreachable host gets one network-failure line, never the auth block above --
    the two refusals must stay visibly different."""
    url = "https://192.0.2.1/e2ec7/doesnotmatter.git"
    message = f"doesnotmatter ({url}): could not reach {url}: No response from repository within 10s (connect issue?)"
    with patch(
        "frappe_manager.site_manager.bench_config.AppConfig.validate_repos_batch",
        classmethod(lambda cls, apps, token, max_workers=10: _apps_preflight_result(message)),
    ):
        result, bench_service_cls = _invoke(cli, ["fresh", "--apps", url])

    assert result.exit_code == 1
    assert f"could not reach {url}" in _said(result)
    assert "Could not access repository" not in _said(result)
    assert bench_service_cls.return_value.create_bench.called is False


# ----------------------------------- C6: --db-no-verify-hostname is meaningless without --db-ca


def test_db_no_verify_hostname_without_db_ca_is_refused(cli, benches):
    """Without a CA the mariadb client sends no TLS at all, so there is no certificate whose
    hostname --db-no-verify-hostname could even skip checking. Credentials are supplied so the
    missing-credentials refusal (checked first) is not the one that answers instead."""
    result, bench_service_cls = _invoke(
        cli,
        [
            "fresh",
            "--db-host",
            "10.0.0.1",
            "--db-name",
            "freshdb",
            "--db-password",
            "nevertried",
            "--db-no-verify-hostname",
        ],
    )

    assert result.exit_code == 2
    assert "--db-no-verify-hostname needs --db-ca" in _said(result)
    assert bench_service_cls.return_value.create_bench.called is False


def test_db_no_verify_hostname_with_db_ca_passes_the_guard(cli, benches, tmp_path):
    """Negative control: the same flag paired with a real CA file must reach the body."""
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("not a real cert, only read()'s existence check matters here")
    result, bench_service_cls = _invoke(
        cli,
        [
            "fresh",
            "--db-host",
            "10.0.0.1",
            "--db-name",
            "freshdb",
            "--db-password",
            "nevertried",
            "--db-no-verify-hostname",
            "--db-ca",
            str(ca_file),
        ],
    )

    assert "--db-no-verify-hostname needs --db-ca" not in _said(result)
    assert bench_service_cls.return_value.create_bench.called is True


def test_db_site_into_an_external_database_is_refused_before_anything_is_built(cli, benches):
    """The load reads and writes through the bench's own container against fmx's server; a
    schema on someone else's is neither read from nor written to by that path. Caught at the
    flags, not inside the load, so it does not cost a whole create first."""
    result, bench_service_cls = _invoke(
        cli,
        ["newbench", "--db-host", "db.example.com", "--db-name", "sch", "--db-password", "x", "--db-site", "other/tmpl.localhost"],
    )
    assert result.exit_code == 2
    assert "db.example.com" in _said(result)
    assert bench_service_cls.return_value.create_bench.called is False


def test_the_external_refusal_names_a_way_forward(cli, benches):
    """A refusal an operator cannot act on is just a wall."""
    result, _ = _invoke(
        cli,
        ["newbench", "--db-host", "db.example.com", "--db-name", "sch", "--db-password", "x", "--db-site", "other/tmpl.localhost"],
    )
    assert "--db-host" in _said(result)
