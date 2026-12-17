from pathlib import Path
from typing import Any

import tomlkit
from pydantic import BaseModel, ConfigDict, Field

from frappe_manager import BENCHES_DIRNAME, CLI_FM_CONFIG_PATH, LEGACY_BENCHES_DIRNAME
from frappe_manager.migration_manager.version import Version
from frappe_manager.ssl_manager import DNS_PROVIDER
from frappe_manager.ssl_manager.dns_provider import DNSProviderConfig
from frappe_manager.utils import toml_document
from frappe_manager.utils.config_keys import collect_unknown_keys, unwrap_toml_value


class FMValidationConfig(BaseModel):
    """Validation settings for Frappe Manager operations."""

    # extra="allow": an unrecognised key here must be reported by `collect_unknown_keys`, never
    # raised on -- fm_config.toml is read by every `fm` command before the migration gate runs,
    # so raising on a typo would break all of fm, not just one bench.
    model_config = ConfigDict(extra="allow")

    enforce_domain_uniqueness: bool = Field(default=True, description="Enforce domain uniqueness across benches")

    def get_toml_doc(self):
        model_dict = self.model_dump(exclude_none=True)
        toml_doc = tomlkit.document()
        for key, value in model_dict.items():
            toml_doc[key] = value
        return toml_doc

    @classmethod
    def import_from_toml_doc(cls, toml_doc):
        return cls(**toml_doc)


class FMContainerLogConfig(BaseModel):
    """Log limits for ONE service, under [logs.containers.<service>] (e.g. [logs.containers.frappe]), overriding the [logs] defaults."""

    # extra="allow": see the design note on FMValidationConfig above; same file, same reasoning.
    model_config = ConfigDict(extra="allow")

    max_size: str | None = Field(
        default=None,
        description="Max size of one log file for this service (10m, 512k, 1g). Unset inherits [logs].container_max_size.",
    )

    max_files: int | None = Field(
        default=None,
        description="Log files kept for this service. Unset inherits [logs].container_max_files.",
    )

    def get_toml_doc(self):
        model_dict = self.model_dump(exclude_none=True)
        toml_doc = tomlkit.document()
        for key, value in model_dict.items():
            toml_doc[key] = value
        return toml_doc

    @classmethod
    def import_from_toml_doc(cls, toml_doc):
        return cls(**toml_doc)


class FMLogsConfig(BaseModel):
    """Logging configuration for file and console output."""

    # extra="allow": see the design note on FMValidationConfig above; same file, same reasoning.
    model_config = ConfigDict(extra="allow")

    file_level: str = Field(
        default="DEBUG",
        description="Log level for file logs (DEBUG, INFO, WARNING, ERROR, CRITICAL)",
    )

    container_max_size: str = Field(
        default="10m",
        description="Max size of one container log file before docker rotates it (docker's own "
        "size syntax: 10m, 512k, 1g). Applied to every service fmx writes into a compose file.",
    )

    container_max_files: int = Field(
        default=3,
        description="Container log files kept per service. Worst case on disk for one service is "
        "container_max_size x container_max_files; a bench runs about ten services.",
    )

    containers: dict[str, FMContainerLogConfig] = Field(
        default_factory=dict,
        description="Per-service overrides, keyed by compose service name: [logs.containers.frappe], "
        '[logs.containers."long-worker"]. A chatty service can keep more than the rest.',
    )

    def get_toml_doc(self):
        model_dict = self.model_dump(exclude_none=True)
        toml_doc = tomlkit.document()
        for key, value in model_dict.items():
            toml_doc[key] = value
        return toml_doc

    @classmethod
    def import_from_toml_doc(cls, toml_doc):
        return cls(**toml_doc)


class FMPruneConfig(BaseModel):
    """Disk-hygiene retention (`[prune]` in fm_config.toml).

    Host-wide defaults for `fm prune` and `fm services prune`; a bench's own `[prune]`
    table overrides per key, and command flags override both. Cleanup only ever happens
    when one of those commands runs -- never as a side effect of another operation.
    """

    # extra="allow": see the design note on FMValidationConfig above; same file, same reasoning.
    model_config = ConfigDict(extra="allow")

    keep_backup_sessions: int = Field(
        default=3,
        description="Backup sessions (timestamped dirs under backups/migrations and backups/workers) "
        "kept per location by the prune commands. The newest session is never pruned.",
    )
    keep_log_archives: int = Field(
        default=3,
        description="Rotated .gz archives kept per log file by the prune commands.",
    )
    rotate_logs_over: str = Field(
        default="10M",
        description="Only log files larger than this are rotated (e.g. '500K', '10M', '1G').",
    )

    def get_toml_doc(self):
        model_dict = self.model_dump(exclude_none=True)
        toml_doc = tomlkit.document()
        for key, value in model_dict.items():
            toml_doc[key] = value
        return toml_doc

    @classmethod
    def import_from_toml_doc(cls, toml_doc):
        return cls(**toml_doc)


class FMOutputConfig(BaseModel):
    """Terminal output appearance: color THEME + layout STYLE + token overrides."""

    # extra="allow": see the design note on FMValidationConfig above; same file, same reasoning.
    model_config = ConfigDict(extra="allow")

    theme: str = Field(
        default="default",
        description="Output color theme: default, mono (color-blind safe), high-contrast. Env: FMX_THEME.",
    )
    style: str = Field(
        default="none",
        description="Output layout: none (default), box, rail. Env: FMX_STYLE.",
    )
    colors: dict[str, str] = Field(
        default={},
        description="Per-token style overrides, e.g. 'fm.env.prod' = 'bold magenta'.",
    )

    def get_toml_doc(self):
        model_dict = self.model_dump(exclude_none=True)
        toml_doc = tomlkit.document()
        for key, value in model_dict.items():
            toml_doc[key] = value
        return toml_doc

    @classmethod
    def import_from_toml_doc(cls, toml_doc):
        return cls(**toml_doc)


class FMNetworkConfig(BaseModel):
    """Subnets fmx's own shared networks occupy on this host."""

    # extra="allow": see the design note on FMValidationConfig above; same file, same reasoning.
    model_config = ConfigDict(extra="allow")

    subnet_cidr: str | None = Field(
        default=None,
        description="CIDR subnet for the frontend-network (e.g. 10.1.0.0/16)",
    )
    proxy_ip: str | None = Field(
        default=None,
        description="Static IP of nginx-proxy on frontend-network (e.g. 10.1.0.2)",
    )
    backend_subnet_cidr: str | None = Field(
        default=None,
        description="CIDR subnet for the backend-network (e.g. 10.2.0.0/16)",
    )

    @property
    def configured(self) -> bool:
        return bool(self.subnet_cidr and self.proxy_ip)


class FMProxyConfig(BaseModel):
    """Where the global proxy publishes, on the HOST side only.

    These are PUBLISH mappings (`8080:80`), never the ports nginx listens on inside the container:
    fm pins every served domain to the proxy's container address in the bench containers, so a
    site's server-side calls to itself reach it on 443 and moving the listener breaks all of them.
    `HTTP_PORT`/`HTTPS_PORT` are deliberately never set.
    """

    # extra="allow": see the design note on FMValidationConfig above; same file, same reasoning.
    model_config = ConfigDict(extra="allow")

    http_port: int = Field(default=80, description="Host port published to the proxy's :80")
    https_port: int = Field(default=443, description="Host port published to the proxy's :443")
    bind: str | None = Field(
        default=None,
        description="Host address the proxy publishes on; absent means every interface",
    )

    @property
    def moved(self) -> bool:
        return self.http_port != 80 or self.https_port != 443

    @property
    def https_suffix(self) -> str:
        """What a redirect must append. Empty on the default port, so the rendered config of a
        host that never touched this feature is byte-identical to before it existed."""
        return "" if self.https_port == 443 else f":{self.https_port}"


def recognised_fm_config_keys() -> frozenset[str]:
    """Every top-level fm_config.toml key `FMConfigManager.import_from_toml` treats as meaningful.

    Derived from `FMConfigManager.model_fields` rather than listed a second time, for the same
    reason as `recognised_bench_config_keys` in bench_config.py: a field added or renamed here
    changes the recognised set for free. Five names are not fields and are added by hand:
    `ssl` (the table `dns_providers` is read out of), `schema` (kept in `_raw_config`,
    never a pydantic field), its pre-1.0.0 spelling `migration_state`, the pre-1.0.0 top-level
    `[cloudflare]` table this reader still folds into `dns_providers` by hand, and the retired
    top-level `version` key (v1.0.0's migration strips both from disk; recognised-but-inert until
    then so a not-yet-migrated file is not warned about its own keys).
    """
    return frozenset(FMConfigManager.model_fields) | {"ssl", "schema", "migration_state", "cloudflare", "version"}


def recognised_global_schema_keys() -> frozenset[str]:
    """Every `[schema]` key this file itself gives meaning to: `version` (read in
    `get_system_migration_version`, written in `set_system_migration_version`) and the two
    spellings it has had before, `migrated_to` and `system_migrated_to` (seeded from at load,
    renamed on disk by v1.0.0's migration; recognised so a not-yet-migrated host is not warned
    about its own ledger).

    `[schema]` is kept as a raw dict in `_raw_config`, never a pydantic field (see the
    `extra="allow"` comment on `FMConfigManager` below and `import_from_toml`'s handling of the
    table), so it has no `model_extra` of its own for `collect_unknown_keys` to walk into -- the
    same hole bench_config.py's `[ssl]` has, and the same fix: an explicit recognised set,
    checked by hand in `import_from_toml`, derived here instead of hand-listed a second time
    there.
    """
    return frozenset({"version", "migrated_to", "system_migrated_to"})


class FMConfigManager(BaseModel):
    # extra="allow": without this, a top-level stray in fm_config.toml (a mistyped table header
    # or bare key) would be silently dropped -- `export_to_toml`'s `toml_document.apply` prune
    # deletes any key the model does not produce on the very next ordinary write. Retained the
    # same way `BenchConfig` retains one (see `retained_top_level` in bench_config.py): fm never
    # deletes a key it does not understand, at any depth.
    model_config = ConfigDict(extra="allow")

    root_path: Path
    dns_providers: dict[str, DNSProviderConfig] | None = Field(
        None,
        description=(
            "Labelled DNS-01 credential sets shared by every bench on this host, keyed by label. "
            "A bench-level entry with the same label wins. The set labelled 'cloudflare' is the "
            "default account a certificate gets when it names no label."
        ),
    )
    ngrok_auth_token: str | None = Field(None, description="Ngrok authentication token")
    validation: FMValidationConfig = Field(default=FMValidationConfig())
    logs: FMLogsConfig = Field(default=FMLogsConfig())
    prune: FMPruneConfig = Field(default=FMPruneConfig())
    network: FMNetworkConfig = Field(default=FMNetworkConfig())
    proxy: FMProxyConfig = Field(default=FMProxyConfig())
    output: FMOutputConfig = Field(default=FMOutputConfig())

    def __init__(self, **data):
        super().__init__(**data)
        self._raw_config = {}

    def get_system_migration_version(self) -> Version:
        """The global services & configuration ledger: the version `fm services migrate` last
        completed. THE single source of truth for that tier -- both migration gates and the
        executor's own discovery read it through here. One key: `[schema].version`,
        symmetric with the bench ledger in bench_config.toml. Legacy spellings (the pre-rename
        `system_migrated_to`, the retired top-level `version`) are seeded into this key by
        `import_from_toml`, never read here. Absent entirely means "never migrated / unknown"
        and reads as 0.0.0, the same convention as a bench with no `[schema]`.

        Reads through a local `schema_data` rather than the `self._raw_config[...]`
        chain inline, so this method's literal key read is visible to the AST guard test in
        `tests/unit/site_manager/test_config_surface.py` the same way `[ssl]`'s hand-read keys
        in bench_config.py are: that scan only recognises `name.get("key")` on a plain local
        variable, not a subscript-of-a-subscript.
        """
        if hasattr(self, "_raw_config") and "schema" in self._raw_config:
            schema_data = self._raw_config["schema"]
            version_str = schema_data.get("version")
            if version_str:
                return Version(version_str)
        return Version("0.0.0")

    def set_system_migration_version(self, version: Version) -> None:
        """Stamp the ledger. Writes `version` and pops the pre-rename spellings `migrated_to` and
        `system_migrated_to`: `export_to_toml` writes `_raw_config["schema"]` back verbatim, so a
        lingering old key here would be resurrected on disk by every later save. Together with the
        export prune retiring the top-level `version` key, the first stamp on a legacy host
        leaves exactly one version key on disk. Persists immediately: the ledger is what a
        concurrent gate would read."""
        if not hasattr(self, "_raw_config"):
            self._raw_config = {}

        if "schema" not in self._raw_config:
            self._raw_config["schema"] = {}

        self._raw_config["schema"]["version"] = str(version.version)
        self._raw_config["schema"].pop("migrated_to", None)
        self._raw_config["schema"].pop("system_migrated_to", None)
        self.export_to_toml()


    def _baseline_a_new_host(self, path: Path) -> None:
        """Record the current version on a config file that does not exist yet.

        Creating the state and recording its version are ONE operation, the rule every schema
        migration tool converged on -- `alembic stamp head` after `create_all`, `flyway baseline`,
        `rails db:schema:load` inserting every version. Forget it and a freshly created store looks
        ancient: fm's gates read an absent `[schema].version` as 0.0.0, refuse with "run
        `fm services migrate` first", and that command refuses an unknown version rather than
        replaying every migration ever shipped. A brand new host sat between the two refusals.

        Here, in the writer, rather than at the callers: this file comes into existence as a
        byproduct of whichever setting is saved first (the auto-sized subnet, an ngrok token, DNS
        credentials), and none of those callers has any business knowing about migrations. Putting
        it at the one point the file can be created makes an unstamped config unconstructable.

        NOT applied when benches already exist beside the config, OR when a services compose
        file already exists beside it. Both are a host whose config was lost or deleted, not a
        new one, and both may genuinely need migrating -- baselining would skip that silently.
        Flyway carries the same caveat on `baselineOnMigrate`, for the same reason. fm refuses to
        guess and the gate says so.

        The services check is the compose FILE, not the directory: `services/` can exist empty
        (a halted first install, `fmx self uninstall` leaving root-owned cache dirs it could not
        remove) and that shape is indistinguishable from a brand new host, so it must still
        baseline. Only `docker-compose.yml` actually existing is real pre-existing state --
        the same test `ServicesManager.entrypoint_checks` uses to decide "is this an install".
        """
        from frappe_manager.utils.helpers import get_current_fm_version

        benches = path.parent / BENCHES_DIRNAME
        legacy_benches = path.parent / LEGACY_BENCHES_DIRNAME
        if (benches.is_dir() and any(entry.is_dir() for entry in benches.iterdir())) or (
            legacy_benches.is_dir() and any(entry.is_dir() for entry in legacy_benches.iterdir())
        ):
            return

        if (path.parent / "services" / "docker-compose.yml").is_file():
            return

        if not hasattr(self, "_raw_config"):
            self._raw_config = {}
        self._raw_config.setdefault("schema", {})["version"] = get_current_fm_version()

    def export_to_toml(self, path: Path | None = None) -> None:
        # Default to the file this config was LOADED from (`root_path`), never a module-level
        # constant: `set_system_migration_version` saves through this default, and a constant
        # here would make a config imported from any other path (tests, tooling) silently
        # clobber the OPERATOR'S real ~/frappe/fm_config.toml -- its ledger, network table, and
        # ngrok token.
        if path is None:
            path = Path(self.root_path)

        if not path.exists() and self.get_system_migration_version() == Version("0.0.0"):
            self._baseline_a_new_host(path)
        # dns_providers is written by hand below, nested under [ssl]; leaving it in the dump would
        # also emit it as a flat top-level key.
        exclude = {"root_path", "dns_providers"}

        fm_config_dict = self.model_dump(exclude=exclude, exclude_none=True)

        if hasattr(self, "_raw_config") and "schema" in self._raw_config:
            fm_config_dict["schema"] = self._raw_config["schema"]

        # [output] records a LOOK, and a look re-read from code is as correct as one read from
        # the file, so only a value the operator actually chose is written. The operational
        # tables are deliberately not treated this way: a written subnet_cidr or http_port PINS
        # that value, so a future fmx shipping different defaults cannot move a host that is
        # already built. A theme has nothing to pin.
        #
        # Keys this model does not know (extra="allow") are kept whatever their value: dropping
        # one would delete something a reader wrote on purpose, and `apply` prunes from disk
        # exactly what is missing here.
        output = fm_config_dict.get("output")
        if isinstance(output, dict):
            cosmetic_defaults = {"theme": "default", "style": "none", "colors": {}}
            for key, default in cosmetic_defaults.items():
                if key in output and output[key] == default:
                    del output[key]
            if not output:
                del fm_config_dict["output"]

        desired: dict = dict(fm_config_dict)

        # [ssl.dns_providers.<label>], matching the bench-side table. Attached only when
        # non-empty: a host with no labelled credentials must not grow an empty [ssl] section.
        # `model_extra` is checked alongside `exists`: a label existing only because of a typo'd
        # key would otherwise be silently dropped here even though `DNSProviderConfig` retained
        # it, turning `import_from_toml`'s warning about that key into a lie.
        ssl_table = tomlkit.table()
        if self.dns_providers:
            dns = tomlkit.table()
            for label, provider_config in self.dns_providers.items():
                if provider_config.exists or provider_config.model_extra:
                    dns[label] = provider_config.get_toml_doc()
            if len(dns) > 0:
                ssl_table["dns_providers"] = dns
        if len(ssl_table) > 0:
            desired["ssl"] = ssl_table

        # Applied onto the document already on disk so a comment the reader wrote survives the save;
        # `apply` prunes keys the model no longer produces, which is what retires `[cloudflare]`.
        toml_doc = toml_document.load_or_new(path)
        toml_document.apply(toml_doc, desired)

        # Atomic and 0600 from creation (see toml_document.save): the primary store for DNS-01
        # credentials and the ngrok token now that certificates carry no copy; a partial write
        # here would leave an EMPTY fm_config.toml, breaking every fm command on the host.
        try:
            toml_document.save(path, toml_doc)
        except Exception as e:
            raise RuntimeError(f"Failed to write FM config to {path}: {e}") from e

    @classmethod
    def defaults(cls, path: Path = CLI_FM_CONFIG_PATH) -> "FMConfigManager":
        """The config fm would have with nothing on disk, for a file that cannot be parsed.

        Delegates to the real loader against a name that is never created, so these defaults
        cannot drift from the ones a host with no config already gets.
        """
        config = cls.import_from_toml(path.parent / f".{path.name}.absent")
        return config.model_copy(update={"root_path": path})

    @classmethod
    def import_from_toml(cls, path: Path = CLI_FM_CONFIG_PATH) -> "FMConfigManager":
        input_data = {}

        input_data["root_path"] = str(path)
        input_data["ngrok_auth_token"] = None
        input_data["validation"] = FMValidationConfig()
        input_data["logs"] = FMLogsConfig()
        input_data["prune"] = FMPruneConfig()
        input_data["network"] = FMNetworkConfig()
        input_data["output"] = FMOutputConfig()
        input_data["dns_providers"] = None

        raw_config_data = {}

        # Dotted paths for a stray inside [schema], the one hand-read table with no model of its
        # own to hold a stray as `model_extra` -- see `recognised_global_schema_keys`.
        hand_read_unknown_keys: list[str] = []

        # Populated only when the file exists; merged into `input_data` below so a stray this
        # loader does not recognise round-trips through `model_extra` instead of being silently
        # dropped by `export_to_toml`'s prune.
        retained_top_level: dict[str, Any] = {}

        if path.exists():
            data = tomlkit.parse(path.read_text())

            # A misspelled top-level key or table header (e.g. `[validaton]`) parses cleanly and
            # is never looked at below -- the same silent-drop hazard as the bench-side reader.
            # Read by every `fm` command, so a typo warns rather than raises: `retained_top_level`
            # below carries it onto `fm_config_instance`'s own `model_extra`, the root of
            # `collect_unknown_keys`'s walk, so it is found below (as a bare key, no dotted
            # prefix) without a separate hand-list like bench_config's `[ssl]` needs.
            top_level_unknown_keys = set(data.keys()) - recognised_fm_config_keys()
            retained_top_level = {key: unwrap_toml_value(data[key]) for key in top_level_unknown_keys}


            input_data["ngrok_auth_token"] = data.get("ngrok_auth_token", None)

            if "validation" in data:
                input_data["validation"] = FMValidationConfig(**data["validation"])

            if "logs" in data:
                input_data["logs"] = FMLogsConfig(**data["logs"])

            if "prune" in data:
                input_data["prune"] = FMPruneConfig(**data["prune"])

            if "network" in data:
                input_data["network"] = FMNetworkConfig(**data["network"])

            if "proxy" in data:
                input_data["proxy"] = FMProxyConfig(**data["proxy"])

            if "output" in data:
                input_data["output"] = FMOutputConfig(**data["output"])

            dns_providers = {}
            for label, provider_data in ((data.get("ssl") or {}).get("dns_providers") or {}).items():
                if isinstance(provider_data, dict):
                    dns_providers[label] = DNSProviderConfig.import_from_toml_doc(provider_data)

            # A pre-1.0.0 file keeps its default account in a top-level `[cloudflare]` table,
            # folded into the `cloudflare` label here rather than left to the migration:
            # `export_to_toml` rebuilds the whole file, so any write before migration would
            # silently drop the credential, and `migrate_services` never runs once the
            # infrastructure version is current -- the loss would be unrecoverable. An existing
            # label wins, since it is the newer spelling. The whole table is splatted, not just
            # the three named credential fields, so an unrecognised key (e.g. `api_toekn`) still
            # survives via `DNSProviderConfig`'s own extra="allow".
            legacy = data.get("cloudflare")
            if isinstance(legacy, dict) and DNS_PROVIDER.cloudflare.value not in dns_providers:
                legacy_entry = DNSProviderConfig(
                    **{key: unwrap_toml_value(value) for key, value in legacy.items() if key != "provider"},
                    provider=DNS_PROVIDER.cloudflare,
                )
                # `exists` alone would drop a table that holds nothing but a typo (no valid
                # api_token/api_key ever reaches it either way): `model_extra` catches that case so
                # the stray still survives, while a table with neither real credentials nor an
                # unrecognised key still grows no empty label.
                if legacy_entry.exists or legacy_entry.model_extra:
                    dns_providers[DNS_PROVIDER.cloudflare.value] = legacy_entry

            input_data["dns_providers"] = dns_providers or None

            # `[migration_state]` is `[schema]`'s pre-1.0.0 spelling. Read here, never written:
            # the table is captured under its new name, and v1.0.0's migration is what removes the
            # old one from disk.
            schema_table_name = "schema" if "schema" in data else "migration_state"
            if schema_table_name in data:
                import json

                # `json.loads(json.dumps(...))` strips tomlkit's `Item` wrapper in one pass over
                # the whole table (unlike `unwrap_toml_value`'s key-by-key stripping elsewhere).
                # Captured unfiltered, before the stray check below: `export_to_toml` writes this
                # dict back verbatim, so a stray here survives a save regardless of whether it is
                # "recognised".
                schema_data = json.loads(json.dumps(data[schema_table_name]))
                raw_config_data["schema"] = schema_data

                # Same hole `[ssl]` has in bench_config.py: hand-read, not splatted into a model,
                # so a typo'd key parses cleanly and `collect_unknown_keys` cannot find it either
                # -- `_raw_config` is a plain dict, not a `BaseModel`, with no `model_extra` for
                # that walk to reach. Hence the explicit check here, unioned into the same
                # message below.
                if isinstance(schema_data, dict):
                    hand_read_unknown_keys.extend(
                        f"{schema_table_name}.{key}"
                        for key in set(schema_data.keys()) - recognised_global_schema_keys()
                    )

            # THE one place legacy ledger spellings are understood, and memory-only: read here
            # BEFORE any migration runs, so a pre-rename file must still resolve correctly or a
            # v0.19 host would read 0.0.0 and discovery would re-select the frozen v0.19
            # migration. Disk is cut over by the write path instead (the first stamp writes
            # `[schema].version`; the export prune retires the top-level `version` key).
            # Precedence runs newest to oldest: `migrated_to` (v1.0.0-cycle), `system_migrated_to`
            # (its predecessor), then top-level `version` (pre-ledger hosts, where it doubled as
            # one).
            schema = raw_config_data.setdefault("schema", {})
            if isinstance(schema, dict) and not schema.get("version"):
                legacy_ledger = (
                    schema.get("migrated_to")
                    or schema.get("system_migrated_to")
                    or unwrap_toml_value(data.get("version"))
                )
                if legacy_ledger:
                    schema["version"] = str(legacy_ledger)
            if not raw_config_data["schema"]:
                del raw_config_data["schema"]

        input_data.update(retained_top_level)
        fm_config_instance = cls(**input_data)
        fm_config_instance._raw_config = raw_config_data

        # `collect_unknown_keys` walks every `extra="allow"` model from this instance down,
        # including top-level strays (`retained_top_level` put them on this instance's own
        # `model_extra` before the walk). The one region outside its reach is `[schema]`
        # -- raw JSON in `_raw_config`, no model, no `model_extra` -- so `hand_read_unknown_keys`
        # is unioned in: strays from either family report through the SAME warning, never two.
        all_unknown_keys = sorted(set(collect_unknown_keys(fm_config_instance)) | set(hand_read_unknown_keys))
        if all_unknown_keys:
            from frappe_manager.output_manager import warn_or_log

            warn_or_log(
                "metadata_manager",
                f"fm_config.toml has unrecognised key(s) {', '.join(all_unknown_keys)}; "
                "check for a typo, since fmx will not use them.",
            )

        return fm_config_instance
