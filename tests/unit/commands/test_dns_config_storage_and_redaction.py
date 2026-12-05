"""G6: `fmx ssl dns-config cloudflare` stores a labelled credential set per-bench or globally, and
`--show` must never print the secret back -- only whether one is set.
"""

from unittest.mock import MagicMock, patch

from frappe_manager.commands.ssl import dns_helpers
from frappe_manager.ssl_manager import DNS_PROVIDER

PROVIDER_NAME = "Cloudflare"
TOKEN = "cf_FAKETOKEN0000"
LABEL = "acct-global"
BENCH_LABEL = "acct-bench"


def _ctx(services=None) -> MagicMock:
    ctx = MagicMock()
    ctx.obj = {"services": services or MagicMock()}
    return ctx


def _printed(output: MagicMock) -> str:
    return " ".join(c.args[0] for c in output.print.call_args_list if c.args)


def test_a_labelled_global_credential_set_is_written_to_fm_config(tmp_path):
    fm_config = MagicMock()
    fm_config.dns_providers = None

    with (
        patch.object(dns_helpers.FMConfigManager, "import_from_toml", return_value=fm_config),
        patch.object(dns_helpers, "get_global_output_handler", return_value=MagicMock()),
    ):
        dns_helpers._configure_dns_credentials(
            _ctx(), PROVIDER_NAME, None, api_token=TOKEN, api_key=None, email=None, label=LABEL
        )

    assert fm_config.dns_providers[LABEL].api_token == TOKEN
    fm_config.export_to_toml.assert_called_once_with()


def test_a_labelled_bench_credential_set_is_written_to_the_bench_config(tmp_path):
    bench = MagicMock()
    bench.bench_config.dns_providers = None
    bench.bench_config.root_path = tmp_path / "bench_config.toml"
    bench_cls = MagicMock()
    bench_cls.get_object.return_value = bench

    with patch.object(dns_helpers, "Bench", bench_cls):
        dns_helpers._configure_dns_credentials(
            _ctx(), PROVIDER_NAME, "mybench", api_token=TOKEN, api_key=None, email=None, label=BENCH_LABEL
        )

    assert bench.bench_config.dns_providers[BENCH_LABEL].api_token == TOKEN
    bench.bench_config.export_to_toml.assert_called_once_with(bench.bench_config.root_path)


def test_a_bench_scoped_set_never_touches_the_global_config(tmp_path):
    """The two scopes are separate files; writing one must not reach the other."""
    bench = MagicMock()
    bench.bench_config.dns_providers = None
    bench.bench_config.root_path = tmp_path / "bench_config.toml"
    bench_cls = MagicMock()
    bench_cls.get_object.return_value = bench

    with (
        patch.object(dns_helpers, "Bench", bench_cls),
        patch.object(dns_helpers.FMConfigManager, "import_from_toml") as import_global,
    ):
        dns_helpers._configure_dns_credentials(
            _ctx(), PROVIDER_NAME, "mybench", api_token=TOKEN, api_key=None, email=None, label=BENCH_LABEL
        )

    import_global.assert_not_called()


def test_show_masks_the_token_as_set_rather_than_printing_it():
    fm_config = MagicMock()
    fm_config.dns_providers = {LABEL: dns_helpers.DNSProviderConfig(provider=DNS_PROVIDER.cloudflare, api_token=TOKEN)}
    output = MagicMock()

    with (
        patch.object(dns_helpers.FMConfigManager, "import_from_toml", return_value=fm_config),
        patch.object(dns_helpers, "get_global_output_handler", return_value=output),
    ):
        dns_helpers._show_dns_credentials(_ctx(), PROVIDER_NAME, benchname=None, label=None)

    printed = _printed(output)
    assert TOKEN not in printed
    assert LABEL in printed
    assert "(set)" in printed


def test_show_with_no_credentials_names_what_is_missing_not_a_blank_screen():
    fm_config = MagicMock()
    fm_config.dns_providers = None
    output = MagicMock()

    with (
        patch.object(dns_helpers.FMConfigManager, "import_from_toml", return_value=fm_config),
        patch.object(dns_helpers, "get_global_output_handler", return_value=output),
    ):
        dns_helpers._show_dns_credentials(_ctx(), PROVIDER_NAME, benchname=None, label=f"missing-{LABEL}")

    assert f"No 'missing-{LABEL}'" in _printed(output)


def test_remove_deletes_the_labelled_entry_and_persists():
    fm_config = MagicMock()
    fm_config.dns_providers = {LABEL: dns_helpers.DNSProviderConfig(provider=DNS_PROVIDER.cloudflare, api_token=TOKEN)}
    output = MagicMock()

    with (
        patch.object(dns_helpers.FMConfigManager, "import_from_toml", return_value=fm_config),
        patch.object(dns_helpers, "get_global_output_handler", return_value=output),
    ):
        dns_helpers._remove_dns_credentials(_ctx(), PROVIDER_NAME, benchname=None, label=LABEL)

    assert fm_config.dns_providers is None
    fm_config.export_to_toml.assert_called_once_with()
