"""Characterization of certificate construction in `ssl_manager/external_domain_manager.py`.

`ExternalDomainConfigManager.to_ssl_certificate` is the only place that turns a stored
`external_domains.toml` entry into a live certificate object, and it was uncovered (~16%).
It builds the same shape that `commands/ssl/bench_helpers.py` and
`commands/ssl/external_helpers.py` build, with one extra input: `acme_client`
comes from the stored config rather than from the model default.

These tests pin the observable contract of that construction so any consolidation is provably
behaviour-preserving:

  * challenge selection is an exact string match on ``"dns01"``; EVERYTHING else -- including
    ``"DNS01"``, ``"dns-01"`` and ``""`` -- falls through to ``http01``;
  * a truthy stored ``delegation_cname`` reaches the certificate's ``delegation_cname``, a falsy
    one (None or "") leaves it None. That field, not a class, is what acme.sh dispatches on: it
    receives ``--challenge-alias`` exactly when the value is truthy;
  * `ssl_type` is always `SUPPORTED_SSL_TYPES.le`, ignoring the stored `ssl_type` string;
  * the built certificate carries no credential of any kind (they are resolved from
    ``[ssl.dns_providers]`` at issuance, so a certificate must never hold one);
  * `acme_client` is threaded through from the config with and without delegation;
  * a missing domain yields None.

Two levels are exercised: `to_ssl_certificate` in isolation (stubbing `get_domain`, so configs
that cannot survive a TOML round-trip can still be fed in) and end-to-end through a real
`external_domains.toml` under `tmp_path`. No docker, no network, no real ~/frappe.
"""

from pathlib import Path
from unittest.mock import patch

import pytest

from frappe_manager.ssl_manager import LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager import external_domain_manager as edm
from frappe_manager.ssl_manager.certificate import RETIRED_CERTIFICATE_KEYS, CustomCertificate
from frappe_manager.ssl_manager.external_domain_manager import ExternalDomainConfig, ExternalDomainConfigManager
from frappe_manager.ssl_manager.letsencrypt_certificate import LetsencryptSSLCertificate

DOMAIN = "app.example.com"
ADDED_AT = "2026-01-14T12:00:00"


def _config(**overrides) -> ExternalDomainConfig:
    """A stored config with the documented defaults, overridable per test."""
    kwargs = {
        "domain": DOMAIN,
        "ssl_type": "letsencrypt",
        "added_at": ADDED_AT,
        "challenge_type": "http01",
    }
    kwargs.update(overrides)
    return ExternalDomainConfig(**kwargs)


def _manager(tmp_path: Path) -> ExternalDomainConfigManager:
    return ExternalDomainConfigManager(tmp_path / "nginx-proxy" / "external_domains.toml")


def test_reading_does_not_create_the_registry(tmp_path):
    """Constructing this to ASK what exists must not invent the file it reads. One of the seven
    construction sites is `fm services start`, so creating it here left an external-domains
    registry on every host that has never had an external domain."""
    manager = _manager(tmp_path)

    assert manager.list_domains() == []
    assert not manager.config_path.exists()


def test_the_first_add_is_what_creates_it(tmp_path):
    """The write has to land somewhere, and this is the moment there is finally something to
    record -- otherwise dropping the constructor write would just lose the registry."""
    manager = _manager(tmp_path)

    manager.add_domain(_config())

    assert manager.config_path.exists()
    assert [d.domain for d in manager.list_domains()] == [_config().domain]


def _cert_for(tmp_path: Path, config: ExternalDomainConfig):
    """Run `to_ssl_certificate` against an exact in-memory config, bypassing TOML storage."""
    manager = _manager(tmp_path)
    with patch.object(manager, "get_domain", return_value=config) as get_domain:
        cert = manager.to_ssl_certificate(config.domain)
    get_domain.assert_called_once_with(config.domain)
    return cert


class TestChallengeTypeSelection:
    """`config.challenge_type` (a plain string) -> `LETSENCRYPT_PREFERRED_CHALLENGE`."""

    def test_dns01_string_selects_dns01_challenge(self, tmp_path):
        cert = _cert_for(tmp_path, _config(challenge_type="dns01"))

        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.dns01

    def test_http01_string_selects_http01_challenge(self, tmp_path):
        cert = _cert_for(tmp_path, _config(challenge_type="http01"))

        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.http01

    @pytest.mark.parametrize(
        "stored",
        [
            "DNS01",
            "Dns01",
            "dns-01",
            " dns01",
            "dns01 ",
            "tls-alpn-01",
            "",
            "http-01",
            "garbage",
        ],
    )
    def test_anything_other_than_exact_dns01_falls_back_to_http01(self, tmp_path, stored):
        """Selection is an exact `== "dns01"` match; there is no normalisation or validation."""
        cert = _cert_for(tmp_path, _config(challenge_type=stored))

        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.http01, (
            f"stored challenge_type {stored!r} must fall through to http01"
        )

    def test_challenge_selection_applies_to_the_delegation_branch_too(self, tmp_path):
        cert = _cert_for(tmp_path, _config(challenge_type="dns01", delegation_cname="app-example-com.fm.com"))

        assert cert.delegation_cname == "app-example-com.fm.com"
        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.dns01

    def test_unknown_challenge_in_delegation_branch_also_falls_back(self, tmp_path):
        cert = _cert_for(tmp_path, _config(challenge_type="whatever", delegation_cname="app-example-com.fm.com"))

        assert cert.delegation_cname == "app-example-com.fm.com"
        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.http01


class TestDelegationSelection:
    """`delegation_cname` is a plain field, so its VALUE is the whole contract.

    acme.sh gets `--challenge-alias` when the field is truthy and not otherwise, so the empty
    string matters as much as None: a falsy value must not become a delegation.
    """

    def test_no_cname_leaves_the_delegation_unset(self, tmp_path):
        cert = _cert_for(tmp_path, _config())

        assert type(cert) is LetsencryptSSLCertificate
        assert cert.delegation_cname is None

    def test_cname_reaches_the_certificate(self, tmp_path):
        cert = _cert_for(tmp_path, _config(delegation_cname="app-example-com.fm.com"))

        assert type(cert) is LetsencryptSSLCertificate
        assert cert.delegation_cname == "app-example-com.fm.com"

    @pytest.mark.parametrize("falsy_cname", [None, ""])
    def test_falsy_cname_leaves_the_delegation_unset(self, tmp_path, falsy_cname):
        """An empty string must not become a truthy `--challenge-alias` argument."""
        cert = _cert_for(tmp_path, _config(delegation_cname=falsy_cname))

        assert not cert.delegation_cname

    def test_missing_domain_returns_none(self, tmp_path):
        manager = _manager(tmp_path)

        assert manager.to_ssl_certificate("nope.example.com") is None


class TestCertificateFields:
    @pytest.mark.parametrize("cname", [None, "app-example-com.fm.com"])
    def test_domain_is_taken_from_the_stored_config(self, tmp_path, cname):
        cert = _cert_for(tmp_path, _config(domain="other.example.com", delegation_cname=cname))

        assert cert.domain == "other.example.com"

    @pytest.mark.parametrize("cname", [None, "app-example-com.fm.com"])
    def test_unrecognised_ssl_type_falls_back_to_letsencrypt(self, tmp_path, cname):
        """Only the exact strings "custom" and "dev" select their branches; anything else keeps
        the Let's Encrypt path, so an old registry with a typo still renews instead of crashing."""
        cert = _cert_for(tmp_path, _config(ssl_type="something-else", delegation_cname=cname))

        assert cert.ssl_type is SUPPORTED_SSL_TYPES.le

    @pytest.mark.parametrize("cname", [None, "app-example-com.fm.com"])
    def test_the_certificate_carries_no_credential_at_all(self, tmp_path, cname):
        """Credentials are resolved from `[ssl.dns_providers]` at issuance, never stored here.

        A copy on the certificate is not merely redundant: it outlives revocation, and it defeated
        `fm ssl dns-config cloudflare --remove`.
        """
        cert = _cert_for(tmp_path, _config(challenge_type="dns01", delegation_cname=cname))

        assert RETIRED_CERTIFICATE_KEYS.isdisjoint(cert.model_dump())

    @pytest.mark.parametrize("cname", [None, "app-example-com.fm.com"])
    def test_acme_client_comes_from_the_stored_config(self, tmp_path, cname):
        """This is the one input the command-layer builder does not have."""
        cert = _cert_for(tmp_path, _config(acme_client="certbot", delegation_cname=cname))

        assert cert.acme_client == "certbot"

    @pytest.mark.parametrize("cname", [None, "app-example-com.fm.com"])
    def test_acme_client_default_is_acme_sh(self, tmp_path, cname):
        cert = _cert_for(tmp_path, _config(delegation_cname=cname))

        assert cert.acme_client == "acme.sh"

    @pytest.mark.parametrize("cname", [None, "app-example-com.fm.com"])
    def test_system_state_fields_are_left_at_their_model_defaults(self, tmp_path, cname):
        cert = _cert_for(tmp_path, _config(delegation_cname=cname))

        assert cert.enabled is True
        assert cert.hsts == "off"
        assert cert.dns_provider is None

    def test_exact_field_set_without_delegation(self, tmp_path):
        """Guards against a kwarg being silently added or dropped by a refactor."""
        cert = _cert_for(tmp_path, _config(challenge_type="dns01", acme_client="certbot"))

        assert cert.model_dump() == {
            "domain": DOMAIN,
            "ssl_type": SUPPORTED_SSL_TYPES.le,
            "challenge_type": LETSENCRYPT_PREFERRED_CHALLENGE.dns01,
            "enabled": True,
            "hsts": "off",
            "acme_client": "certbot",
            # None because a standalone certificate has no bench, so there is no bench-scoped
            # `[ssl.dns_providers]` for a label to name; `fm ssl add` refuses --dns-provider
            # together with --standalone rather than record a binding nothing reads.
            "dns_provider": None,
            "delegation_cname": None,
        }

    def test_exact_field_set_with_delegation(self, tmp_path):
        cert = _cert_for(
            tmp_path,
            _config(challenge_type="dns01", acme_client="certbot", delegation_cname="app-example-com.fm.com"),
        )

        assert cert.model_dump() == {
            "domain": DOMAIN,
            "ssl_type": SUPPORTED_SSL_TYPES.le,
            "challenge_type": LETSENCRYPT_PREFERRED_CHALLENGE.dns01,
            "enabled": True,
            "hsts": "off",
            "acme_client": "certbot",
            "dns_provider": None,
            "delegation_cname": "app-example-com.fm.com",
        }


class TestRoundTripThroughStorage:
    def test_added_dns01_delegated_domain_round_trips_with_its_delegation(self, tmp_path):
        manager = _manager(tmp_path)
        manager.add_domain(
            _config(challenge_type="dns01", delegation_cname="app-example-com.fm.com", acme_client="certbot")
        )

        cert = manager.to_ssl_certificate(DOMAIN)

        assert type(cert) is LetsencryptSSLCertificate
        assert cert.domain == DOMAIN
        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.dns01
        assert cert.delegation_cname == "app-example-com.fm.com"
        assert cert.acme_client == "certbot"

    def test_added_http01_domain_round_trips_to_a_plain_certificate(self, tmp_path):
        manager = _manager(tmp_path)
        manager.add_domain(_config())

        cert = manager.to_ssl_certificate(DOMAIN)

        assert type(cert) is LetsencryptSSLCertificate
        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.http01
        assert cert.acme_client == "acme.sh"

    def test_removed_domain_no_longer_yields_a_certificate(self, tmp_path):
        manager = _manager(tmp_path)
        manager.add_domain(_config())

        assert manager.remove_domain(DOMAIN) is True
        assert manager.to_ssl_certificate(DOMAIN) is None

    def test_legacy_preferred_challenge_key_still_selects_dns01(self, tmp_path):
        """`_load` renames the pre-rename key, so old files keep their challenge."""
        config_path = tmp_path / "nginx-proxy" / "external_domains.toml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            "[domains.app_example_com]\n"
            f'domain = "{DOMAIN}"\n'
            'ssl_type = "letsencrypt"\n'
            f'added_at = "{ADDED_AT}"\n'
            'preferred_challenge = "dns01"\n'
            'email = "legacy@example.com"\n'
        )

        cert = ExternalDomainConfigManager(config_path).to_ssl_certificate(DOMAIN)

        assert type(cert) is LetsencryptSSLCertificate
        assert cert.challenge_type is LETSENCRYPT_PREFERRED_CHALLENGE.dns01
        assert cert.acme_client == "acme.sh"

    def test_empty_cname_is_dropped_by_storage_and_yields_a_plain_certificate(self, tmp_path):
        manager = _manager(tmp_path)
        manager.add_domain(_config(delegation_cname=""))

        assert manager.get_domain(DOMAIN).delegation_cname is None
        assert type(manager.to_ssl_certificate(DOMAIN)) is LetsencryptSSLCertificate


# --------------------------------------------------------------------------------------
# stray/unknown keys must never cost a whole entry
# --------------------------------------------------------------------------------------
#
# `ExternalDomainConfig` used to be a plain dataclass: `ExternalDomainConfig(**value)` raises
# TypeError on any keyword it does not declare, so `_load` caught that and skipped the WHOLE
# entry, and the next `add_domain`/`remove_domain` -- which rebuilds `external_domains.toml`
# from six named keys per entry -- deleted it from disk outright. `extra="allow"` fixes the
# parse; these tests pin that the fix also survives the rebuild, warns instead of staying silent,
# and that a certificate the entry describes is still discoverable for renewal.


def _write_stray_key_entry(tmp_path: Path, extra_line: str = 'mistyped_field = "oops"\n') -> Path:
    config_path = tmp_path / "nginx-proxy" / "external_domains.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        "[domains.stray_example_com]\n"
        f'domain = "{DOMAIN}"\n'
        'ssl_type = "letsencrypt"\n'
        f'added_at = "{ADDED_AT}"\n'
        'challenge_type = "http01"\n'
        'acme_client = "acme.sh"\n' + extra_line
    )
    return config_path


class TestStrayKeyRetention:
    def test_stray_key_survives_an_unrelated_add_domain_and_remove_domain(self, tmp_path):
        config_path = _write_stray_key_entry(tmp_path)
        manager = ExternalDomainConfigManager(config_path)

        manager.add_domain(_config(domain="other.example.com"))
        after_add = config_path.read_text()
        assert 'mistyped_field = "oops"' in after_add
        assert f'domain = "{DOMAIN}"' in after_add

        manager.remove_domain("other.example.com")
        after_remove = config_path.read_text()
        assert 'mistyped_field = "oops"' in after_remove
        assert f'domain = "{DOMAIN}"' in after_remove

        # every real field, not just the domain, is intact
        config = manager.get_domain(DOMAIN)
        assert config.domain == DOMAIN
        assert config.ssl_type == "letsencrypt"
        assert config.added_at == ADDED_AT
        assert config.challenge_type == "http01"
        assert config.acme_client == "acme.sh"
        assert config.model_extra == {"mistyped_field": "oops"}

    def test_stray_key_warns_the_operator_and_never_touches_stdout(self, tmp_path, capsys, monkeypatch):
        calls = []
        real_warn_or_log = edm.warn_or_log

        def spy(component, message):
            calls.append((component, message))
            real_warn_or_log(component, message)

        monkeypatch.setattr(edm, "warn_or_log", spy)

        config_path = _write_stray_key_entry(tmp_path)
        manager = ExternalDomainConfigManager(config_path)
        manager.get_domain(DOMAIN)

        assert any("mistyped_field" in message for _component, message in calls)
        assert calls[0][0] == "external_domain_manager"
        # warn_or_log never prints; it goes through the output handler or the file logger only
        assert capsys.readouterr().out == ""

    def test_stray_key_entry_stays_discoverable_for_renewal(self, tmp_path):
        """Mirrors what `commands/ssl/external_helpers.py`'s renew path checks before renewing:
        `domain_exists` then `to_ssl_certificate` for a single domain, `list_domains` for 'all'.
        """
        config_path = _write_stray_key_entry(tmp_path)
        manager = ExternalDomainConfigManager(config_path)

        assert manager.domain_exists(DOMAIN) is True
        assert DOMAIN in [d.domain for d in manager.list_domains()]

        cert = manager.to_ssl_certificate(DOMAIN)
        assert cert is not None
        assert cert.domain == DOMAIN


class TestMalformedEntryPreservation:
    """A required field missing (no `domain` key at all) cannot be turned into an
    `ExternalDomainConfig` no matter how permissive the model is. fm keeps skipping it for
    `get_domain`/`domain_exists`/renewal, but -- unlike before this fix -- the raw entry is
    preserved verbatim across an unrelated write, and the operator is warned once per read
    instead of the entry silently vanishing on the next `add_domain`/`remove_domain`.
    """

    def _write_malformed_entry(self, tmp_path: Path) -> Path:
        config_path = tmp_path / "nginx-proxy" / "external_domains.toml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            "[domains.broken_example_com]\n"
            'ssl_type = "letsencrypt"\n'
            f'added_at = "{ADDED_AT}"\n'
            'challenge_type = "http01"\n'
        )
        return config_path

    def test_malformed_entry_survives_an_unrelated_add_domain(self, tmp_path):
        config_path = self._write_malformed_entry(tmp_path)
        manager = ExternalDomainConfigManager(config_path)

        manager.add_domain(_config(domain="fine.example.com"))

        raw = config_path.read_text()
        assert "[domains.broken_example_com]" in raw
        assert 'ssl_type = "letsencrypt"' in raw
        assert manager.domain_exists("fine.example.com") is True

    def test_malformed_entry_warns_and_is_not_resolvable_for_renewal(self, tmp_path, monkeypatch):
        calls = []
        monkeypatch.setattr(edm, "warn_or_log", lambda component, message: calls.append(message))

        config_path = self._write_malformed_entry(tmp_path)
        manager = ExternalDomainConfigManager(config_path)

        assert manager.domain_exists("broken.example.com") is False
        assert manager.list_domains() == []
        assert any("broken_example_com" in message for message in calls)


class TestIssuerBranching:
    """`to_ssl_certificate` branches on the STORED ssl_type: renew and remove hand its result to
    the service factory, which dispatches on the object's own type -- a Let's Encrypt object for a
    custom or dev entry would renew it against ACME and remove it down the wrong path."""

    def test_custom_entry_builds_a_custom_certificate_without_sources(self, tmp_path):
        cert = _cert_for(tmp_path, _config(ssl_type="custom", challenge_type=None))

        assert type(cert) is CustomCertificate
        assert cert.ssl_type is SUPPORTED_SSL_TYPES.custom
        assert cert.cert_source is None
        assert cert.key_source is None

    def test_dev_entry_builds_a_dev_typed_certificate(self, tmp_path):
        cert = _cert_for(tmp_path, _config(ssl_type="dev", challenge_type=None))

        assert cert.ssl_type is SUPPORTED_SSL_TYPES.dev

    def test_dns_provider_label_reaches_the_certificate(self, tmp_path):
        """The label is what renewal authenticates with; dropping it here is how a renewal would
        silently fall back to the default account -- the exact failure the old refusal guarded."""
        cert = _cert_for(tmp_path, _config(challenge_type="dns01", dns_provider="acct-b"))

        assert cert.dns_provider == "acct-b"

    def test_dns_provider_round_trips_through_storage(self, tmp_path):
        manager = _manager(tmp_path)
        manager.add_domain(_config(challenge_type="dns01", dns_provider="acct-b"))

        stored = manager.get_domain(DOMAIN)
        assert stored.dns_provider == "acct-b"
        assert manager.to_ssl_certificate(DOMAIN).dns_provider == "acct-b"

    def test_custom_entry_round_trips_without_a_challenge_key(self, tmp_path):
        """custom/dev have no ACME challenge; the key is absent on disk, not null or faked."""
        manager = _manager(tmp_path)
        manager.add_domain(_config(ssl_type="custom", challenge_type=None))

        text = manager.config_path.read_text()
        assert "challenge_type" not in text
        assert type(manager.to_ssl_certificate(DOMAIN)) is CustomCertificate
