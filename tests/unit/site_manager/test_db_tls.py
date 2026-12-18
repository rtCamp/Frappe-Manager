"""B6: an external database's CA, installed by `fm create --db-ca`/`fm update --db-ca`, must land
exactly at `config/tls/<site>/db-ca.pem` (the path `MYSQL_HOME`/`db_ssl_ca` both point at --
`test_site_env_tls.py` pins which site's directory an exec is handed, not that `install_site_ca`
itself writes the file there) and be usable afterwards: `my.cnf` naming it, and the bench-wide
bundle carrying it for the worker/schedule containers.
"""

from pathlib import Path

from frappe_manager.site_manager.modules import db_tls

SITE = "shop.example.com"
OTHER = "app.example.com"

_PEM = "-----BEGIN CERTIFICATE-----\nMIIB...fake...\n-----END CERTIFICATE-----\n"


def _ca_source(tmp_path: Path, name: str = "rds-ca.pem", body: str = _PEM) -> Path:
    source = tmp_path / name
    source.write_text(body)
    return source


def test_the_ca_lands_at_config_tls_site_db_ca_pem(tmp_path):
    bench_path = tmp_path / "bench"
    ca_source = _ca_source(tmp_path)

    install_path = db_tls.install_site_ca(bench_path, SITE, ca_source)

    dest = db_tls.tls_host_root(bench_path) / SITE / "db-ca.pem"
    assert dest.is_file()
    assert dest.read_text() == _PEM
    # The container path handed back for `db_ssl_ca` names the same site directory.
    assert install_path == f"{db_tls.TLS_CONTAINER_ROOT}/{SITE}/db-ca.pem"


def test_rerunning_with_the_already_installed_path_does_not_blow_up(tmp_path):
    """`fm update --db-ca` with the path it last installed must be a no-op, not a
    copy-file-onto-itself crash (`shutil.copyfile` refuses when source and dest are the same
    file)."""
    bench_path = tmp_path / "bench"
    ca_source = _ca_source(tmp_path)
    db_tls.install_site_ca(bench_path, SITE, ca_source)
    installed = db_tls.site_tls_host_dir(bench_path, SITE) / db_tls.CA_FILE_NAME

    db_tls.install_site_ca(bench_path, SITE, installed)

    assert installed.read_text() == _PEM


def test_a_second_cas_pem_replaces_the_first_for_the_same_site(tmp_path):
    """A rotated CA must actually overwrite the old bytes, not silently keep them because the
    destination already existed."""
    bench_path = tmp_path / "bench"
    db_tls.install_site_ca(bench_path, SITE, _ca_source(tmp_path, "old.pem", _PEM))
    rotated = "-----BEGIN CERTIFICATE-----\nROTATED\n-----END CERTIFICATE-----\n"

    db_tls.install_site_ca(bench_path, SITE, _ca_source(tmp_path, "new.pem", rotated))

    dest = db_tls.tls_host_root(bench_path) / SITE / "db-ca.pem"
    assert dest.read_text() == rotated


def test_my_cnf_names_the_sites_own_ca_not_another_sites(tmp_path):
    bench_path = tmp_path / "bench"
    db_tls.install_site_ca(bench_path, SITE, _ca_source(tmp_path))

    my_cnf = (db_tls.tls_host_root(bench_path) / SITE / "my.cnf").read_text()

    assert db_tls.site_ca_container_path(SITE) in my_cnf
    assert db_tls.site_ca_container_path(OTHER) not in my_cnf


def test_the_bench_bundle_carries_every_installed_sites_ca(tmp_path):
    """The worker/schedule containers read one bundle, not a per-site file: it must contain
    every site's CA that has been installed so far."""
    bench_path = tmp_path / "bench"
    first = "-----BEGIN CERTIFICATE-----\nFIRST\n-----END CERTIFICATE-----"
    second = "-----BEGIN CERTIFICATE-----\nSECOND\n-----END CERTIFICATE-----"
    db_tls.install_site_ca(bench_path, SITE, _ca_source(tmp_path, "a.pem", first))
    db_tls.install_site_ca(bench_path, OTHER, _ca_source(tmp_path, "b.pem", second))

    bundle = (db_tls.tls_host_root(bench_path) / db_tls.CA_BUNDLE_NAME).read_text()

    assert first in bundle
    assert second in bundle


def test_removing_the_only_sites_tls_deletes_the_bundle_not_an_empty_one(tmp_path):
    """An empty ssl-ca file is worse than none: the mariadb client fails to load it."""
    bench_path = tmp_path / "bench"
    db_tls.install_site_ca(bench_path, SITE, _ca_source(tmp_path))
    bundle = db_tls.tls_host_root(bench_path) / db_tls.CA_BUNDLE_NAME
    assert bundle.is_file()

    db_tls.remove_site_tls(bench_path, SITE)

    assert not bundle.exists()
