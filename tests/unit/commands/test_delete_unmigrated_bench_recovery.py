"""`fmx delete` against a bench `BenchConfig` cannot fully describe: an unmigrated or
rolled-back bench (empty `[sites]`, top-level `ssl_certificates`), a sibling still on the
pre-1.0.0 `[deploy_state]` shape, and a `bench_config.toml` that will not parse at all.

`BenchConfig.collect_from_data` deliberately reads only the post-1.0.0 shapes (see its
comment on `[sites]`/`[ssl]`), on the stated assumption that a bench reaching it has been
migrated. `fmx delete` is exempt from the migration gate, so that assumption is false for
exactly the bench a delete is most likely to be cleaning up. These tests pin the recovery
paths added for that: `Bench.site_schemas`/`_legacy_ssl_certificates` (read straight off
disk, exercised here through delete.py's own wrappers), `_baked_images`'s `[deploy_state]`
fallback, and `_resolve_bench_or_cleanup`'s widened unloadable-config fallback.
"""

from importlib import import_module
from unittest.mock import MagicMock

from frappe_manager.commands.delete import _baked_images, _blast_radius, _site_schemas
from frappe_manager.site_manager.bench_service import BenchService
from frappe_manager.site_manager.site import SiteSchema
from frappe_manager.ssl_manager import SUPPORTED_SSL_TYPES
from frappe_manager.ssl_manager.certificate import SSLCertificate

# `frappe_manager.commands` re-exports the `delete` FUNCTION under the same name, shadowing the
# module, so the module has to be imported explicitly to patch its globals.
delete_cmd = import_module("frappe_manager.commands.delete")

BENCH = "shop"
SITE = "shop.localhost"


def test_recovered_certificates_get_their_own_plan_row():
    """The plan must not read as "nothing kept" just because `[ssl].certificates` is empty."""
    schemas = [SiteSchema(site=SITE, schema="fm_shop_a1", external_host=None)]
    certs = [SSLCertificate(domain=SITE, ssl_type=SUPPORTED_SSL_TYPES.dev)]

    rows = _blast_radius(schemas, True, certificates=certs)

    assert any("1 certificate" in label and SITE in value for label, value in rows)


def test_no_certificates_means_no_certificate_row():
    """The common, already-migrated case must not grow a redundant row beside the generic
    'containers, workspace, certificates' line."""
    schemas = [SiteSchema(site=SITE, schema="fm_shop_a1", external_host=None)]

    rows = _blast_radius(schemas, True, certificates=[])

    assert not any("certificate" in label and "dropped" in label for label, _value in rows)


def _deploy_state_bench(root, bench: str, *, current: str):
    (root / bench).mkdir(parents=True, exist_ok=True)
    body = (
        f'name = "{bench}"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'
        f'\n[deploy_state]\ncurrent_image = "{current}"\n'
    )
    (root / bench / "bench_config.toml").write_text(body)


def test_baked_images_protects_an_unmigrated_siblings_current_image(tmp_path, monkeypatch):
    """BUG: a sibling still on `[deploy_state]` (unmigrated, or `fmx migrate` rolled back) read
    as "no deployments" under `deployed.get('current')` alone, so its current image was never
    protected and a delete on another bench could remove it out from under a stopped sibling."""
    root = tmp_path / "sites"
    (root / BENCH).mkdir(parents=True)
    (root / BENCH / "bench_config.toml").write_text(f'name = "{BENCH}"\n')
    _deploy_state_bench(root, "neighbour", current="local/shared:1")
    monkeypatch.setattr(delete_cmd, "CLI_BENCHES_DIRECTORY", root)

    bench = MagicMock(name="Bench")
    bench.name = BENCH
    bench.docker_client.images.return_value = [{"Repository": "local/shared", "Tag": "1"}]
    bench.docker_client.image_labels.return_value = {}

    assert _baked_images(bench) == []


def test_an_unloadable_bench_config_still_recovers_its_sites_from_disk(tmp_path):
    """`_site_schemas` (the plan) must agree with what the real removal goes on to find: both
    fall back to `_create_cleanup_bench`, whose `.path` still names the real bench directory, so
    `site_schemas()` recovers the site from its `site_config.json` even though the config that
    would normally enumerate it cannot be parsed at all."""
    root = tmp_path / "sites"
    bench_dir = root / BENCH
    bench_dir.mkdir(parents=True)
    (bench_dir / "bench_config.toml").write_text("this is [ not valid toml\n")
    site_dir = bench_dir / "workspace" / "frappe-bench" / "sites" / SITE
    site_dir.mkdir(parents=True)
    (site_dir / "site_config.json").write_text('{"db_name": "fm_shop_a1"}')

    bench_service = BenchService(root, MagicMock(), output_handler=MagicMock())

    schemas = _site_schemas(bench_service, BENCH)

    assert [s.site for s in schemas] == [SITE]
    assert schemas[0].schema == "fm_shop_a1"


def test_a_completely_missing_bench_still_reports_no_sites(tmp_path):
    """The other unloadable case: nothing on disk at all, not even a directory."""
    root = tmp_path / "sites"
    root.mkdir()
    bench_service = BenchService(root, MagicMock(), output_handler=MagicMock())

    assert _site_schemas(bench_service, "ghost") == []
