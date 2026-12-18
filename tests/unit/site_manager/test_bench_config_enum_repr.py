"""A bench created by published 0.20.0 can carry `environment = "FMBenchEnvType.dev"` or
`restart_policy = "RestartPolicyEnum.on_failure"` instead of the plain value: tomlkit 0.15.3+
stopped unwrapping a `(str, Enum)` member on assignment, writing its Python repr instead of the
value it mixes in (see the tomlkit pin in pyproject.toml), and whichever tomlkit a 0.20.0 install
resolved decided whether it hit this. `fmx list`/`migrate` must still load that bench: these models
are `extra="allow"` specifically so a degraded read degrades, never raises (see the repo's own
incident notes on that).

Every enum-typed field a published fm ever wrote to bench_config.toml is covered here:
`environment_type`/`restart_policy` (BenchConfig), `ssl_type`/`challenge_type` (a certificate
entry, read through `CERTIFICATE_ADAPTER`'s discriminated union), and `provider` (a DNS-01
credential set). `runtime`/`sites.*.database.type` are NOT: `BenchRuntime`/`DatabaseEngine` did not
exist in any published release, so there is no legacy spelling to accept for them.
"""

import pytest

from frappe_manager.site_manager.bench_config import BenchConfig, FMBenchEnvType, RestartPolicyEnum
from frappe_manager.ssl_manager import DNS_PROVIDER, LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES

_MINIMAL = 'name = "x.localhost"\ndeveloper_mode = false\nadmin_tools = false\n'


def _bench(tmp_path, body: str) -> BenchConfig:
    path = tmp_path / "bench_config.toml"
    path.write_text(_MINIMAL + body)
    return BenchConfig.import_from_toml(path)


def test_environment_type_accepts_the_pre_1_0_0_repr_spelling(tmp_path):
    bc = _bench(tmp_path, 'environment = "FMBenchEnvType.dev"\n')

    assert bc.environment_type == FMBenchEnvType.dev


@pytest.mark.parametrize(
    ("repr_spelling", "member"),
    [
        ("RestartPolicyEnum.no", RestartPolicyEnum.no),
        ("RestartPolicyEnum.always", RestartPolicyEnum.always),
        # These two members spell their VALUE with a hyphen ("on-failure") while their repr names
        # the Python member ("on_failure"): coercion has to look the repr up by member name, not
        # by re-spelling the value, or exactly these two would be missed.
        ("RestartPolicyEnum.on_failure", RestartPolicyEnum.on_failure),
        ("RestartPolicyEnum.unless_stopped", RestartPolicyEnum.unless_stopped),
    ],
)
def test_restart_policy_accepts_the_pre_1_0_0_repr_spelling_for_every_member(tmp_path, repr_spelling, member):
    bc = _bench(tmp_path, f'environment = "prod"\nrestart_policy = "{repr_spelling}"\n')

    assert bc.restart_policy == member


def test_environment_type_and_restart_policy_still_accept_their_real_value_spelling(tmp_path):
    bc = _bench(tmp_path, 'environment = "dev"\nrestart_policy = "on-failure"\n')

    assert bc.environment_type == FMBenchEnvType.dev
    assert bc.restart_policy == RestartPolicyEnum.on_failure


def test_environment_type_garbage_still_raises(tmp_path):
    """Neither a real value nor a repr of this enum: must fail exactly like it does today, not be
    silently swallowed by the new coercion."""
    with pytest.raises(Exception, match="(?i)validation"):
        _bench(tmp_path, 'environment = "banana"\n')


def test_restart_policy_garbage_still_raises(tmp_path):
    with pytest.raises(Exception, match="(?i)validation"):
        _bench(tmp_path, 'environment = "prod"\nrestart_policy = "banana"\n')


def test_certificate_ssl_type_and_challenge_type_accept_the_repr_spelling(tmp_path):
    """`CERTIFICATE_ADAPTER` dispatches on the raw `ssl_type` string BEFORE any field validator
    runs (pydantic resolves a discriminated union ahead of field validation), so a repr value here
    fails with "no matching variant" rather than the usual validation error if left uncleaned."""
    bc = _bench(
        tmp_path,
        'environment = "prod"\n[[ssl.certificates]]\ndomain = "x.localhost"\n'
        'ssl_type = "SUPPORTED_SSL_TYPES.le"\nchallenge_type = "LETSENCRYPT_PREFERRED_CHALLENGE.dns01"\n',
    )

    cert = bc.ssl_certificates[0]
    assert cert.ssl_type == SUPPORTED_SSL_TYPES.le
    assert cert.challenge_type == LETSENCRYPT_PREFERRED_CHALLENGE.dns01


def test_dns_provider_accepts_the_repr_spelling(tmp_path):
    bc = _bench(
        tmp_path,
        'environment = "prod"\n[ssl.dns_providers.cloudflare]\nprovider = "DNS_PROVIDER.cloudflare"\n'
        'api_token = "tok"\n',
    )

    assert bc.dns_providers["cloudflare"].provider == DNS_PROVIDER.cloudflare


def test_a_fresh_config_still_writes_the_clean_value(tmp_path):
    """The write side must not regress: a bench built fresh in code, never touched by the repr
    bug, still saves `"dev"`/`"no"`, never the enum's Python repr."""
    bc = BenchConfig(
        name="x.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.dev,
        restart_policy=RestartPolicyEnum.no,
        root_path=tmp_path / "bench_config.toml",
    )

    bc.export_to_toml(bc.root_path)
    text = bc.root_path.read_text()

    assert 'environment = "dev"' in text
    assert 'restart_policy = "no"' in text
    assert "FMBenchEnvType" not in text
    assert "RestartPolicyEnum" not in text
