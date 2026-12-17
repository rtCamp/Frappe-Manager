"""The DNS-01 credential set model, shared by bench config and global fm config.

It lives here rather than in `site_manager/bench_config.py` because that module imports
`FMConfigManager` from `metadata_manager`, so `metadata_manager` cannot import from it without a
cycle, and both scopes now store labelled credential sets. Keep this module's imports limited to
`pydantic`, `tomlkit` and `frappe_manager.ssl_manager` for the same reason.
"""

import tomlkit
from pydantic import BaseModel, ConfigDict, Field, field_validator

from frappe_manager.ssl_manager import DNS_PROVIDER
from frappe_manager.utils.config_keys import coerce_enum_repr, unwrap_enum_for_toml


class DNSProviderConfig(BaseModel):
    """A labelled set of DNS provider credentials for the DNS-01 challenge."""

    # extra="allow", not "forbid": same reasoning as SSLCertificate (certificate.py) -- an
    # unknown key is retained and reported by the collector with its dotted path instead of
    # raising, since a read path that raises here takes down every command that skips the
    # migration gate.
    model_config = ConfigDict(extra="allow")

    # The table key is a free-form label (an account name, or a least-privilege token's purpose), so
    # the provider type has to be carried in the entry itself.
    provider: DNS_PROVIDER = Field(DNS_PROVIDER.cloudflare, description="DNS provider this credential set is for.")
    # `str`, not `EmailStr`: a malformed value here used to raise at MODEL LOAD, which took down
    # every command on the host, `fmx list` included -- measured on a real 0.19.0 install whose
    # cloudflare email had been hand-edited. `[ssl.dns_providers]` is an optional table that
    # `fmx list` has no interest in, and list is whitelisted out of the migration gate precisely
    # so it degrades rather than raises. The shape is checked where the credential is USED
    # (`ssl_utils.build_dns_credentials`), which is the only place it can be acted on.
    email: str | None = Field(None, description="DNS provider account email (if required).")
    api_token: str | None = Field(None, description="DNS provider API Token.")
    api_key: str | None = Field(None, description="DNS provider API Key.")

    @property
    def exists(self) -> bool:
        """Check if any DNS credentials are configured."""
        return bool(self.api_token or self.api_key)

    @field_validator("provider", mode="before")
    @classmethod
    def _coerce_provider_repr(cls, v):
        """Accept a pre-1.0.0 tomlkit repr value ("DNS_PROVIDER.cloudflare") the same as "cloudflare"."""
        return coerce_enum_repr(v, DNS_PROVIDER)

    def get_toml_doc(self):
        """Convert to TOML document."""
        model_dict = self.model_dump(exclude_none=True)
        toml_doc = tomlkit.document()

        for key, value in model_dict.items():
            toml_doc[key] = unwrap_enum_for_toml(value)
        return toml_doc

    @classmethod
    def import_from_toml_doc(cls, toml_doc):
        """Import from TOML document."""
        return cls(**toml_doc)
