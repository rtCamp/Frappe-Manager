"""Every enum that can reach a config file writes its VALUE, never its Python repr.

tomlkit 0.15.3 stopped unwrapping `(str, Enum)` members on assignment, so an enum written
without normalisation lands as "ClassName.member". That silently made every bench a 0.20.0
install wrote unreadable to 1.0.0. One test over all the fields, so a tomlkit bump that
reintroduces the behaviour fails here instead of on an operator's host.
"""

import re
from enum import Enum

import pytest
import tomlkit

from frappe_manager.site_manager.bench_config import (
    BenchRuntime,
    DatabaseEngine,
    FMBenchEnvType,
    RestartPolicyEnum,
    ssl_certificate_to_toml_doc,
)
from frappe_manager.ssl_manager import DNS_PROVIDER, LETSENCRYPT_PREFERRED_CHALLENGE, SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.dns_provider import DNSProviderConfig
from frappe_manager.ssl_manager.letsencrypt_certificate import LetsencryptSSLCertificate
from frappe_manager.utils import toml_document

# Every enum whose members can be persisted into bench_config.toml or fm_config.toml.
# A new persisted enum belongs here; one that cannot reach a file does not.
PERSISTED_ENUMS = [
    FMBenchEnvType,
    RestartPolicyEnum,
    BenchRuntime,
    DatabaseEngine,
    SUPPORTED_SSL_TYPES,
    LETSENCRYPT_PREFERRED_CHALLENGE,
    DNS_PROVIDER,
]

REPR_SPELLING = re.compile(r"\b(?:" + "|".join(e.__name__ for e in PERSISTED_ENUMS) + r")\.[A-Za-z_]+")


def _members():
    for enum_cls in PERSISTED_ENUMS:
        for member in enum_cls:
            yield enum_cls, member


@pytest.mark.parametrize(("enum_cls", "member"), list(_members()), ids=lambda v: getattr(v, "name", str(v)))
def test_a_persisted_enum_member_is_written_as_its_value(enum_cls, member, tmp_path):
    path = tmp_path / "config.toml"
    doc = tomlkit.document()
    toml_document.apply(
        doc,
        {
            "bare": member,
            "nested": {"inner": member},
            "listed": [member],
        },
    )
    toml_document.save(path, doc)

    text = path.read_text()
    assert REPR_SPELLING.search(text) is None, f"{enum_cls.__name__}.{member.name} written as a repr: {text}"
    assert text.count(f'"{member.value}"') == 3

    reloaded = tomlkit.parse(text)
    assert reloaded["bare"] == member.value
    assert reloaded["nested"]["inner"] == member.value
    assert reloaded["listed"] == [member.value]


def test_a_hand_built_certificate_document_writes_values():
    """`ssl_certificate_to_toml_doc` builds its document itself and never reaches `apply`, so
    the boundary normalisation does not cover it."""
    cert = LetsencryptSSLCertificate(domain="shop.localhost", challenge_type=LETSENCRYPT_PREFERRED_CHALLENGE.http01)

    doc = ssl_certificate_to_toml_doc(cert)

    assert doc is not None
    assert REPR_SPELLING.search(tomlkit.dumps(doc)) is None


def test_a_hand_built_dns_provider_document_writes_values():
    """Same bypass as the certificate writer, via `DNSProviderConfig.get_toml_doc`."""
    config = DNSProviderConfig(provider=DNS_PROVIDER.cloudflare, api_token="t0ken")

    text = tomlkit.dumps(config.get_toml_doc())

    assert REPR_SPELLING.search(text) is None
    assert DNS_PROVIDER.cloudflare.value in text


def test_the_repr_detector_would_actually_catch_a_regression():
    """The assertions above are only worth their lines if the pattern matches what an
    unnormalised write produces."""
    assert REPR_SPELLING.search(f'environment = "{FMBenchEnvType.dev!s}"') is not None
    assert isinstance(FMBenchEnvType.dev, Enum)
