"""Contract tests for the image-based deploy config on BenchConfig.

The new schema splits the old monolithic deploy config into a top-level image
identity, a `[switch]` migrate pipeline (SwitchConfig), a `[build]` image build
config (BuildConfig). These tests lock the
round-trip of each.
"""

import tomlkit

from frappe_manager.site_manager.bench_config import (
    BenchConfig,
    BenchRuntime,
    BuildConfig,
    FMBenchEnvType,
    SwitchConfig,
)


def _mount_bench(path):
    return BenchConfig(
        name="y.localhost",
        developer_mode=True,
        admin_tools=True,
        environment_type=FMBenchEnvType.dev,
        root_path=path,
    )


def _image_bench(path):
    return BenchConfig(
        name="x.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=path,
        runtime=BenchRuntime.image,
        image="ghcr.io/acme/x",
        switch=SwitchConfig(maintenance="migrate"),
        build=BuildConfig(base_image="ghcr.io/rtcamp/frappe-manager-frappe", python_version="3.11", push=True),
    )


def test_runtime_defaults_to_mount(tmp_path):
    bc = _mount_bench(tmp_path / "bench_config.toml")
    assert bc.runtime == BenchRuntime.mount
    assert bc.switch is None


def test_missing_deploy_keys_loads_as_mount(tmp_path):
    # A pre-existing bench_config.toml with no deploy keys must still import as mount.
    path = tmp_path / "bench_config.toml"
    doc = tomlkit.document()
    doc["name"] = "legacy.localhost"
    doc["developer_mode"] = True
    doc["admin_tools"] = True
    doc["environment"] = "dev"
    path.write_text(tomlkit.dumps(doc))

    bc = BenchConfig.import_from_toml(path)
    assert bc.runtime == BenchRuntime.mount
    assert bc.image is None
    assert bc.switch is None
    assert bc.build is None


def test_image_deploy_roundtrip(tmp_path):
    path = tmp_path / "bench_config.toml"
    _image_bench(path).export_to_toml(path)

    bc = BenchConfig.import_from_toml(path)
    assert bc.runtime == BenchRuntime.image
    assert bc.image == "ghcr.io/acme/x"
    assert bc.switch is not None
    assert bc.switch.maintenance == "migrate"
    assert bc.switch.migrate is True
    assert bc.build is not None
    assert bc.build.python_version == "3.11"
    assert bc.build.push is True


def test_additive_assertion_never_roundtrip(tmp_path):
    # maintenance = "never" is the operator-asserted backward-compatible opt-out; it must
    # survive the round-trip, not fall back to the default.
    path = tmp_path / "bench_config.toml"
    bc = BenchConfig(
        name="a.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=path,
        runtime=BenchRuntime.image,
        image="ghcr.io/acme/a",
        switch=SwitchConfig(maintenance="never"),
    )
    bc.export_to_toml(path)

    reloaded = BenchConfig.import_from_toml(path)
    assert reloaded.switch is not None
    assert reloaded.switch.maintenance == "never"


def test_switch_config_retains_an_unknown_key_instead_of_rejecting_it():
    from frappe_manager.utils.config_keys import collect_unknown_keys

    sc = SwitchConfig(migrate=True, bogus_key=True)

    assert sc.migrate is True
    assert collect_unknown_keys(sc) == ["bogus_key"]


def test_maintenance_defaults_to_drain():
    assert SwitchConfig().maintenance == "drain"


def test_retired_maintenance_mode_key_is_inert_not_translated():
    """`maintenance_mode`/`maintenance_mode_phases` never shipped and are gone from the model:
    a stray value under either name is a plain unrecognised extra now, with no effect on
    `maintenance` -- the 1.0.0 migration (`_rewrite_switch_maintenance`) is what translates a
    dev-build bench that still carries them, not this model."""
    sc = SwitchConfig(maintenance_mode=False, maintenance_mode_phases=[])
    assert sc.maintenance == "drain"
