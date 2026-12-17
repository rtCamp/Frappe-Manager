"""Which credential set authenticates a DNS-01 challenge, and what happens when the answer is wrong.

The resolver had no direct coverage while it hardcoded `dns_providers.get("cloudflare")`, which is how
a bench holding two Cloudflare accounts silently issued both certificates against the first token: the
second entry stored fine, round-tripped fine, and was unreachable. Every test here pins one rung of
the lookup, and the first one is the bug itself.

The global config is a real `fm_config.toml` parsed by the real loader rather than a hand-built stub,
because the labelled global table is new and its parsing is part of the contract under test.
"""

from unittest.mock import patch

import pytest

from frappe_manager.metadata_manager import FMConfigManager
from frappe_manager.site_manager.bench_config import BenchConfig, FMBenchEnvType
from frappe_manager.ssl_manager import DNS_PROVIDER, LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.certificate import DevCertificate, SSLCertificate
from frappe_manager.ssl_manager.certificate_exceptions import (
    SSLDNSChallengeCredentailsNotFound,
    SSLDNSProviderNotConfigured,
)
from frappe_manager.ssl_manager.dns_provider import DNSProviderConfig
from frappe_manager.ssl_manager.letsencrypt_certificate import build_letsencrypt_certificate
from frappe_manager.ssl_manager.ssl_utils import get_dns_credentials_for_certificate, resolve_dns_provider
from frappe_manager.utils.config_keys import collect_unknown_keys


def _global_config(tmp_path, body: str = ""):
    """Parse a real global config file, then make the resolver read it instead of the developer's own."""
    path = tmp_path / "fm_config.toml"
    path.write_text('version = "1.0.0.dev0"\n' + body)
    parsed = FMConfigManager.import_from_toml(path)
    return patch.object(FMConfigManager, "import_from_toml", staticmethod(lambda *a, **k: parsed))


def _bench(tmp_path, **labels: DNSProviderConfig) -> BenchConfig:
    return BenchConfig(
        name="x.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=tmp_path / "bench_config.toml",
        dns_providers=dict(labels) or None,
    )


def _cert(dns_provider: str | None = None, challenge=LETSENCRYPT_PREFERRED_CHALLENGE.dns01):
    return build_letsencrypt_certificate("a.example.com", challenge, None, dns_provider=dns_provider)


def _token(token: str) -> DNSProviderConfig:
    return DNSProviderConfig(provider=DNS_PROVIDER.cloudflare, api_token=token)


def test_two_labels_on_one_bench_resolve_to_their_own_tokens(tmp_path):
    """The defect this whole surface exists to fix: both certificates used to get the first token."""
    bench = _bench(tmp_path, cloudflare=_token("tok-OURS"), client=_token("tok-CLIENT"))

    with _global_config(tmp_path):
        ours = get_dns_credentials_for_certificate(_cert(), bench)
        theirs = get_dns_credentials_for_certificate(_cert("client"), bench)

    assert ours == {"CF_Token": "tok-OURS"}
    assert theirs == {"CF_Token": "tok-CLIENT"}


def test_a_bench_label_wins_over_the_same_label_globally(tmp_path):
    """Bench scope is the override; a shared label must not shadow a bench's own credential."""
    bench = _bench(tmp_path, client=_token("tok-BENCH"))
    body = '[ssl.dns_providers.client]\nprovider = "cloudflare"\napi_token = "tok-GLOBAL"\n'

    with _global_config(tmp_path, body):
        assert get_dns_credentials_for_certificate(_cert("client"), bench) == {"CF_Token": "tok-BENCH"}


def test_a_label_configured_only_globally_is_reachable(tmp_path):
    """The point of Option B: one credential, stored once, usable from every bench."""
    bench = _bench(tmp_path)
    body = '[ssl.dns_providers.client]\nprovider = "cloudflare"\napi_token = "tok-GLOBAL"\n'

    with _global_config(tmp_path, body):
        assert get_dns_credentials_for_certificate(_cert("client"), bench) == {"CF_Token": "tok-GLOBAL"}


def test_the_api_key_shape_still_resolves(tmp_path):
    """A Global API Key needs CF_Email alongside CF_Key, unlike a scoped token."""
    body = '[ssl.dns_providers.cloudflare]\nemail = "ops@example.com"\napi_key = "key-LEGACY"\n'

    with _global_config(tmp_path, body):
        creds = get_dns_credentials_for_certificate(_cert(), _bench(tmp_path))

    assert creds == {"CF_Key": "key-LEGACY", "CF_Email": "ops@example.com"}


def test_a_named_label_is_never_satisfied_by_the_default_set(tmp_path):
    """Substituting a different account is the failure this design refuses to make quietly."""
    body = '[ssl.dns_providers.cloudflare]\napi_token = "tok-DEFAULT"\n'

    with _global_config(tmp_path, body), pytest.raises(SSLDNSProviderNotConfigured):
        get_dns_credentials_for_certificate(_cert("client"), _bench(tmp_path))


def test_a_missing_label_names_itself_and_lists_the_ones_that_exist(tmp_path):
    """The operator has to learn which label they meant, so both scopes are reported."""
    bench = _bench(tmp_path, cloudflare=_token("tok-OURS"))
    body = '[ssl.dns_providers.client]\napi_token = "tok-GLOBAL"\n'

    with _global_config(tmp_path, body), pytest.raises(SSLDNSProviderNotConfigured) as exc:
        resolve_dns_provider(_cert("typo"), bench)

    assert "typo" in str(exc.value)
    assert "client" in str(exc.value)
    assert "cloudflare" in str(exc.value)


def test_a_label_that_holds_no_credential_raises_rather_than_falling_back(tmp_path):
    """An entry with only an email satisfies nothing, and falling past it would pick another account."""
    bench = _bench(tmp_path, client=DNSProviderConfig(email="ops@example.com"), cloudflare=_token("tok-OURS"))

    with _global_config(tmp_path), pytest.raises(SSLDNSProviderNotConfigured):
        resolve_dns_provider(_cert("client"), bench)


def test_an_http01_certificate_needs_no_credential_at_all(tmp_path):
    """Resolution must not run for http01, which is why a bench with no DNS config still issues."""
    cert = _cert("client", challenge=LETSENCRYPT_PREFERRED_CHALLENGE.http01)

    with _global_config(tmp_path):
        assert get_dns_credentials_for_certificate(cert, _bench(tmp_path)) is None


def test_nothing_configured_anywhere_is_reported_as_a_missing_credential(tmp_path):
    """Distinct from a bad label: there is no label to blame, so the generic error is correct."""
    with _global_config(tmp_path), pytest.raises(SSLDNSChallengeCredentailsNotFound):
        get_dns_credentials_for_certificate(_cert(), _bench(tmp_path))


def test_a_certificate_without_the_label_field_still_resolves(tmp_path):
    """`resolve_dns_provider` is handed base certificates too, which carry no `dns_provider`."""
    bench = _bench(tmp_path, cloudflare=_token("tok-OURS"))
    dev_cert = SSLCertificate(
        domain="a.example.com",
        ssl_type=SUPPORTED_SSL_TYPES.dev,
        challenge_type=LETSENCRYPT_PREFERRED_CHALLENGE.dns01,
    )

    with _global_config(tmp_path):
        assert resolve_dns_provider(dev_cert, bench).api_token == "tok-OURS"


def test_no_bench_config_at_all_uses_the_global_scope(tmp_path):
    """Standalone certificates (`fm ssl add --standalone`) have no bench to carry labels."""
    body = '[ssl.dns_providers.cloudflare]\napi_token = "tok-GLOBAL"\n'

    with _global_config(tmp_path, body):
        assert get_dns_credentials_for_certificate(_cert()) == {"CF_Token": "tok-GLOBAL"}


def test_a_dev_certificate_stray_named_dns_provider_is_never_resolved(tmp_path):
    """`extra="allow"` retains a stray, but a stray must never become live input to a probe.

    `dns_provider` is declared only on `LetsencryptSSLCertificate`. Loaded onto a `dev` certificate
    it lands in `model_extra`, not the real field: `type(cert).model_fields` never contains it for
    `DevCertificate`. Before the fix, plain `getattr(cert, "dns_provider", None)` resolved the extra
    key anyway (`BaseModel.__getattr__` falls through to `__pydantic_extra__`), so this label would
    have been looked up and, being configured nowhere, raised `SSLDNSProviderNotConfigured` -- the
    exact symptom the finding describes. The label is retained (still collectible below) but must
    never reach the resolver.
    """
    dev_cert = DevCertificate.model_validate({"domain": "a.example.com", "dns_provider": "acct-b"})

    assert collect_unknown_keys(dev_cert) == ["dns_provider"]
    assert "dns_provider" not in type(dev_cert).model_fields

    with _global_config(tmp_path):
        # Nothing is configured anywhere; a resolved stray label would raise. The base default
        # ("cloudflare") is also unconfigured, so the un-shadowed read is a quiet None, not a crash.
        assert resolve_dns_provider(dev_cert, _bench(tmp_path)) is None


class TestAMalformedEmailDoesNotTakeTheHostDown:
    """A bad value in an optional table must not stop fmx reading the host.

    Measured on a real 0.19.0 install whose cloudflare email had been hand-edited to a non-email:
    the model typed it `EmailStr`, so it raised at LOAD and every command died with "1 validation
    error for DNSProviderConfig" -- `fmx list` included, which is whitelisted out of the migration
    gate precisely so it degrades on a host it cannot fully read.
    """

    def test_the_model_keeps_a_malformed_email_instead_of_raising(self):
        provider = DNSProviderConfig(api_key="k", email="not-an-email")

        assert provider.email == "not-an-email"

    def test_it_round_trips_rather_than_being_dropped_on_save(self):
        """extra="allow" retains what it does not understand; a value fmx rewrote or dropped would
        silently edit an operator's own file."""
        provider = DNSProviderConfig(api_key="k", email="not-an-email")

        assert provider.get_toml_doc()["email"] == "not-an-email"

    def test_using_it_for_cloudflare_refuses_and_names_the_fix(self, tmp_path):
        """The check belongs where the credential is acted on: acme.sh would reject CF_Email, so
        say so before a certificate run starts rather than failing inside the challenge."""
        bench = _bench(tmp_path, cloudflare=DNSProviderConfig(api_key="k", email="not-an-email"))

        with pytest.raises(ValueError, match="not an email address"):
            get_dns_credentials_for_certificate(_cert(), bench)

    def test_an_api_token_set_never_looks_at_the_email(self, tmp_path):
        """Token auth sends no CF_Email at all, so a malformed one beside it is inert."""
        bench = _bench(tmp_path, cloudflare=DNSProviderConfig(api_token="t", email="not-an-email"))

        credentials = get_dns_credentials_for_certificate(_cert(), bench)

        assert credentials == {"CF_Token": "t"}
