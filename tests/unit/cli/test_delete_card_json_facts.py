"""B139: `fmx delete --dry-run`'s card and its `--dry-run --json` document must come from the
same facts. Each test here runs the plain card and the `--json` document off one identical setup
and checks every fact the document carries also reads on the card, for both the bench-wide
address and the `BENCH/SITE` one.

Driven through the real `delete` command with a mocked `BenchService`/`Bench`, like
`test_delete_multi_site.py`; a dedicated harness here instead of sharing that file's `_run`
keeps full control over `sites_dir` and `bench_config.deployments`, which the schema and backup
facts this file checks are read from directly rather than through a stand-in.
"""

import json
from importlib import import_module
from unittest.mock import MagicMock, patch

import typer
from typer.testing import CliRunner

from frappe_manager.output_manager import get_global_output_handler
from frappe_manager.site_manager.bench_config import DatabaseEngine
from frappe_manager.site_manager.site import SiteSchema
from frappe_manager.utils.prune import format_size

delete_cmd = import_module("frappe_manager.commands.delete")

runner = CliRunner()

BENCH = "shop"
SITE_A = "a.example.com"
SITE_B = "b.example.com"


def _app():
    app = typer.Typer()
    app.command("delete")(delete_cmd.delete)
    return app


def _said(result) -> str:
    text = result.output.replace("│", " ").replace("┃", " ").replace("╭", " ").replace("╮", " ")
    text = text.replace("╰", " ").replace("╯", " ").replace("─", " ")
    return " ".join(text.split())


def _json_result(output_text: str) -> dict:
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


def _bench_on_disk(root, sites):
    (root / BENCH).mkdir(parents=True)
    body = f'name = "{BENCH}"\ndeveloper_mode = false\nadmin_tools = false\nenvironment = "prod"\n'
    body += "".join(f'\n[sites."{site}"]\n' for site in sites)
    (root / BENCH / "bench_config.toml").write_text(body)
    # A non-trivial file so `dir_size` reads a real, non-zero count: a bug that reported 0
    # unconditionally would otherwise pass this fixture by accident.
    (root / BENCH / "padding.bin").write_bytes(b"x" * 4096)


def _run(argv, *, root, bench, service):
    handler = get_global_output_handler()
    with (
        patch.object(delete_cmd, "CLI_BENCHES_DIRECTORY", root),
        patch("frappe_manager.utils.callbacks.CLI_BENCHES_DIRECTORY", root),
        patch.object(delete_cmd, "BenchService", return_value=service),
        patch.object(handler, "is_interactive", return_value=True),
    ):
        return runner.invoke(_app(), argv, obj={"services": MagicMock(), "verbose": False})


def _bench_service(bench):
    service = MagicMock(name="BenchService")
    service.get_bench.return_value = bench
    return service


# --------------------------------------------------------------------- bench-wide


def test_bench_wide_card_and_json_name_the_same_directory_size(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    bench = MagicMock(name="Bench")
    bench.site_schemas.return_value = [SiteSchema(site=SITE_A, schema="fm_a_9f2c", external_host=None)]
    service = _bench_service(bench)

    card = _said(_run([BENCH, "--all-sites", "--dry-run", "--delete-fm-managed-db"], root=root, bench=bench, service=service))
    payload = _json_result(
        _run([BENCH, "--all-sites", "--dry-run", "--json", "--delete-fm-managed-db"], root=root, bench=bench, service=service).output
    )

    assert payload["dir_bytes"] > 0
    assert format_size(payload["dir_bytes"]) in card


def test_bench_wide_card_and_json_name_the_same_removed_parts(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    bench = MagicMock(name="Bench")
    bench.site_schemas.return_value = [SiteSchema(site=SITE_A, schema="fm_a_9f2c", external_host=None)]
    service = _bench_service(bench)

    card = _said(_run([BENCH, "--all-sites", "--dry-run", "--delete-fm-managed-db"], root=root, bench=bench, service=service))
    payload = _json_result(
        _run([BENCH, "--all-sites", "--dry-run", "--json", "--delete-fm-managed-db"], root=root, bench=bench, service=service).output
    )

    assert payload["removes"] == ["containers", "workspace", "certificates"]
    assert "containers, workspace, certificates" in card


def test_bench_wide_card_and_json_name_the_same_schema_fates(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A, SITE_B])
    schemas = [
        SiteSchema(site=SITE_A, schema="fm_a_9f2c", external_host=None, engine=DatabaseEngine.mariadb),
        SiteSchema(site=SITE_B, schema="prod_erp", external_host="rds.internal"),
    ]
    bench = MagicMock(name="Bench")
    bench.site_schemas.return_value = schemas
    service = _bench_service(bench)

    card = _said(_run([BENCH, "--all-sites", "--dry-run", "--delete-fm-managed-db"], root=root, bench=bench, service=service))
    payload = _json_result(
        _run([BENCH, "--all-sites", "--dry-run", "--json", "--delete-fm-managed-db"], root=root, bench=bench, service=service).output
    )

    assert payload["database"] == [
        {"site": SITE_A, "schema": "fm_a_9f2c", "engine": "mariadb", "dropped": True},
        {"site": SITE_B, "schema": "prod_erp", "external_host": "rds.internal", "dropped": False},
    ]
    assert "fm_a_9f2c" in card
    assert "1 schema dropped" in card
    assert "prod_erp on rds.internal" in card
    assert "external, not fmx's" in card


# --------------------------------------------------------------------- BENCH/SITE


def _site_bench(root, *, schema, backups=None, external_host=None):
    """A `Bench` mock whose `sites_dir`/`bench_config` answer `_single_site_schema` and
    `_site_backup_paths` the way a real `Bench` would, with a real `site_config.json` on disk."""
    sites_dir = root / BENCH / "sites"
    (sites_dir / SITE_A).mkdir(parents=True)
    (sites_dir / SITE_A / "site_config.json").write_text(json.dumps({"db_name": schema} if schema else {}))

    bench = MagicMock(name="Bench")
    bench.sites_dir = sites_dir
    bench.bench_config = MagicMock(name="BenchConfig")
    bench.bench_config.get_database_config.return_value = (
        MagicMock(host=external_host) if external_host else None
    )
    bench.bench_config.get_database.return_value.type = DatabaseEngine.mariadb

    if backups:
        record = MagicMock(backups={SITE_A: backups})
        bench.bench_config.deployments = MagicMock(current=record, previous=None, history=[])
    else:
        bench.bench_config.deployments = None
    return bench


def test_site_scoped_card_and_json_name_the_same_schema_fate(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    bench = _site_bench(root, schema="fm_shop_a_9f2c")
    service = _bench_service(bench)

    card = _said(
        _run([f"{BENCH}/{SITE_A}", "--dry-run", "--delete-fm-managed-db"], root=root, bench=bench, service=service)
    )
    payload = _json_result(
        _run(
            [f"{BENCH}/{SITE_A}", "--dry-run", "--json", "--delete-fm-managed-db"], root=root, bench=bench, service=service
        ).output
    )

    assert payload["database"] == {"site": SITE_A, "schema": "fm_shop_a_9f2c", "engine": "mariadb", "dropped": True}
    assert "fm_shop_a_9f2c" in card
    assert "mariadb" in card
    assert "dropped" in card


def test_site_scoped_card_and_json_name_the_same_external_schema(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    bench = _site_bench(root, schema="prod_erp", external_host="rds.internal")
    service = _bench_service(bench)

    card = _said(_run([f"{BENCH}/{SITE_A}", "--dry-run"], root=root, bench=bench, service=service))
    payload = _json_result(_run([f"{BENCH}/{SITE_A}", "--dry-run", "--json"], root=root, bench=bench, service=service).output)

    assert payload["database"] == {
        "site": SITE_A,
        "schema": "prod_erp",
        "external_host": "rds.internal",
        "dropped": False,
    }
    assert "prod_erp on rds.internal" in card
    assert "external, not fmx's" in card


def test_site_scoped_card_and_json_name_the_same_kept_backups(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    bench = _site_bench(root, schema="fm_shop_a_9f2c", backups="/backups/a-current.sql.gz")
    service = _bench_service(bench)

    card = _said(
        _run([f"{BENCH}/{SITE_A}", "--dry-run", "--delete-fm-managed-db"], root=root, bench=bench, service=service)
    )
    payload = _json_result(
        _run(
            [f"{BENCH}/{SITE_A}", "--dry-run", "--json", "--delete-fm-managed-db"], root=root, bench=bench, service=service
        ).output
    )

    assert payload["backups"] == {"kept": ["/backups/a-current.sql.gz"], "deleted": []}
    assert "/backups/a-current.sql.gz" in card
    assert "1 backup kept" in card


def test_site_scoped_card_and_json_name_the_same_deleted_backups(tmp_path):
    root = tmp_path / "sites"
    _bench_on_disk(root, [SITE_A])
    bench = _site_bench(root, schema="fm_shop_a_9f2c", backups="/backups/a-current.sql.gz")
    service = _bench_service(bench)

    card = _said(
        _run(
            [f"{BENCH}/{SITE_A}", "--dry-run", "--delete-fm-managed-db", "--delete-backups"],
            root=root,
            bench=bench,
            service=service,
        )
    )
    payload = _json_result(
        _run(
            [f"{BENCH}/{SITE_A}", "--dry-run", "--json", "--delete-fm-managed-db", "--delete-backups"],
            root=root,
            bench=bench,
            service=service,
        ).output
    )

    assert payload["backups"] == {"kept": [], "deleted": ["/backups/a-current.sql.gz"]}
    assert "/backups/a-current.sql.gz" in card
    assert "1 backup deleted" in card
