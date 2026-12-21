"""`--db-file` dump restore, shared by `fmx create` and `fmx update`.

One function, called from both commands, so the create failure message's retry command
(`fmx update BENCH/SITE --db-file PATH`) and what that command actually does can never drift
apart. `host_name`/`site_config.json` are rewritten explicitly to the new site's own name rather
than by a blanket search-replace over the restored schema: a dump's `__Auth` rows and serialized
JSON columns would silently corrupt under a text replace that cannot tell old-domain bytes inside
an encrypted value from old-domain bytes that are actually a domain.
"""

from __future__ import annotations

import gzip
import re
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.version import InvalidVersion, Version

from frappe_manager.docker import DockerException
from frappe_manager.site_manager.exceptions import BenchOperationException
from frappe_manager.site_manager.modules.deploy_orchestrator import DeployError, DeployOrchestrator
from frappe_manager.ssl_manager import SUPPORTED_SSL_TYPES

if TYPE_CHECKING:
    from frappe_manager.output_manager import OutputHandler
    from frappe_manager.site_manager.site import Bench

# mysqldump's column order for `tabInstalled Application` has moved between Frappe majors; the
# one thing that stays true is that `app_version` is the quoted literal immediately following
# `app_name`'s own 'frappe' literal, so that pair is what gets matched rather than a position.
_DUMP_FRAPPE_VERSION_RE = re.compile(r"'frappe'\s*,\s*'([0-9]+(?:\.[0-9]+){1,2})[^']*'")
_INSTALLED_VERSION_RE = re.compile(r"""__version__\s*=\s*['"]([0-9]+(?:\.[0-9]+){1,2})""")
# Every app row in `tabInstalled Application`, by name. Same reasoning as the version pattern
# above: match the quoted app_name literals rather than a column position.
_DUMP_APP_NAMES_RE = re.compile(r"'([a-z][a-z0-9_]*)'\s*,\s*'[0-9]+(?:\.[0-9]+){1,2}[^']*'")


class DbFileRestoreError(BenchOperationException):
    pass


def validate_db_file(db_file: Path) -> Path:
    if not db_file.is_file():
        raise ValueError(f"{db_file}: no such file")
    name = db_file.name
    if not name.endswith((".sql", ".sql.gz")):
        raise ValueError(f"--db-file accepts a .sql or .sql.gz dump; {db_file.name} is neither")
    return db_file


def retry_command(bench_name: str, site: str, db_file: Path) -> str:
    """The exact command a failed restore tells the operator to re-run; `fmx create`'s
    failure path and `fmx update` itself both have to print this same string."""
    return f"fmx update {bench_name}/{site} --db-file {db_file}"


def _site_has_certificate(bench: Bench, site: str) -> bool:
    return any(
        cert.domain == site and cert.ssl_type != SUPPORTED_SSL_TYPES.none
        for cert in getattr(bench.bench_config, "ssl_certificates", None) or []
    )


def _dump_frappe_version(text: str) -> str | None:
    match = _DUMP_FRAPPE_VERSION_RE.search(text)
    return match.group(1) if match else None


def _installed_frappe_version(bench: Bench) -> str | None:
    try:
        output = bench.app_manager._container_capture(  # noqa: SLF001 -- cross-module reuse of the bench's own exec helper, same pattern as bench_orchestrator.py's clear-cache call
            "grep -m1 '^__version__' apps/frappe/frappe/__init__.py",
            use_run=False,
        )
    except DockerException:
        return None
    line = output.combined[0] if output and output.combined else ""
    match = _INSTALLED_VERSION_RE.search(line)
    return match.group(1) if match else None


def _warn_if_dump_newer(output: OutputHandler, dump_text: str, bench: Bench) -> None:
    dump_version = _dump_frappe_version(dump_text)
    if not dump_version:
        return
    installed_version = _installed_frappe_version(bench)
    if not installed_version:
        return
    try:
        newer = Version(dump_version) > Version(installed_version)
    except InvalidVersion:
        return
    if newer:
        output.warning(
            f"The dump was taken on Frappe {dump_version}, newer than this image's "
            f"{installed_version}. bench migrate only applies patches forward, so a schema from a "
            "newer Frappe may carry columns or tables this image's apps do not expect. Proceeding anyway."
        )


def _warn_if_apps_missing(output: OutputHandler, dump_text: str, bench: Bench, site: str, db_file: Path) -> None:
    """An app the dump's site had but this bench does not is fatal LATER, inside bench migrate,
    as a bare `ModuleNotFoundError: No module named 'erpnext'` under forty lines of traceback.
    Measured restoring an erpnext site into a frappe-only bench. Said here it costs nothing and
    names the fix; it stays a warning rather than a refusal because the list is parsed from dump
    text, and a false positive must never block a restore that would have worked.
    """
    wanted = set(_DUMP_APP_NAMES_RE.findall(dump_text))
    if not wanted:
        return
    # apps_list, not `apps`: BenchConfig has no `apps` attribute, and reaching for one raised
    # "'BenchConfig' object has no attribute 'apps'" on a real restore. AppConfig.name is the
    # app's own name ("erpnext"), which is what the dump's rows carry.
    present = {app.name for app in (bench.bench_config.apps_list or [])} | {"frappe"}
    missing = sorted(wanted - present)
    if missing:
        output.warning(
            f"The dump's site had {', '.join(missing)} installed and this bench does not, so bench "
            f"migrate will fail on the first doctype those apps own. Add them first with 'fmx apps "
            f"add {bench.name} {' '.join(missing)}', then run '{retry_command(bench.name, site, db_file)}'."
        )


def _cause_line(error: Exception) -> str:
    """The last line that actually says what went wrong, not the traceback above it.

    `bench migrate` fails with a Python traceback, and a DockerException carries every line of
    it: an operator restoring an erpnext dump into a frappe-only bench was handed forty lines of
    importlib frames ending in the one line that mattered. Frappe puts that line last.
    """
    output = getattr(error, "output", None)
    lines = [line.strip() for line in (getattr(output, "combined", None) or []) if line.strip()]
    if not lines:
        return str(error).strip().splitlines()[-1] if str(error).strip() else type(error).__name__
    return lines[-1]


def _stage_sql_file(db_file: Path) -> tuple[str, Path]:
    """Decompressed dump text, plus a plain-`.sql` HOST path `db_import`'s `source` can read.

    `db_import` hands the path it is given straight to MariaDB's `source` command, which cannot
    read gzip itself, so a `.sql.gz` dump is decompressed into a throwaway temp file first; a
    plain `.sql` dump is returned unchanged and nothing is written.
    """
    if db_file.name.endswith(".gz"):
        with gzip.open(db_file, "rb") as f:
            data = f.read()
        tmp = Path(tempfile.mkstemp(suffix=".sql")[1])
        tmp.write_bytes(data)
        return data.decode("utf-8", errors="replace"), tmp
    return db_file.read_text(errors="replace"), db_file


def restore_site_db_file(
    bench: Bench,
    site: str,
    db_file: Path,
    *,
    encryption_key: str | None,
    output: OutputHandler,
    confirmed: bool = True,
) -> None:
    """Load `db_file` over `site`'s schema, rewrite its identity, then bring it up to date.

    `confirmed=True` (the `fmx create` caller's default) skips `_restore_db`'s typed-schema
    confirmation: the site this runs against was just created empty by the same invocation, so
    there is no live data a mistaken address could destroy. `fmx update` passes its own `--yes`
    through instead, because there the site may already be serving real data.
    """
    if encryption_key:
        # Written before the import touches anything: nothing must decrypt `__Auth` under a key
        # that does not match the dump's own.
        bench.set_bench_site_config(site, {"encryption_key": encryption_key})
    else:
        output.warning(
            "no --encryption-key given; if this dump holds encrypted secrets (mail passwords, "
            "OAuth secrets, API tokens) Frappe will mint a new key on first use and those values "
            "will not be readable. Hashed login passwords are unaffected: they are stored key-independently."
        )

    dump_text, sql_path = _stage_sql_file(db_file)
    try:
        _warn_if_dump_newer(output, dump_text, bench)
        _warn_if_apps_missing(output, dump_text, bench, site, db_file)

        orchestrator = DeployOrchestrator(bench, output_handler=output)
        try:
            orchestrator._restore_db(site, sql_path, requested=True, confirmed=confirmed)  # noqa: SLF001 -- the one existing restore import path (deploy_orchestrator._restore_db), reused rather than duplicated
        except (BenchOperationException, DeployError):
            # RestoreNotConfirmed and the external-DB TLS-hint DeployError already carry their own
            # complete message; rewrapping it would only add a redundant "loading X failed" prefix.
            raise
        except Exception as e:
            raise DbFileRestoreError(bench.name, f"loading {db_file.name} into {site} failed: {e}") from e
    finally:
        if sql_path != db_file:
            sql_path.unlink(missing_ok=True)

    scheme = "https" if _site_has_certificate(bench, site) else "http"
    bench.set_bench_site_config(site, {"host_name": f"{scheme}://{site}"})
    output.effect(f"Rewrote host_name to {scheme}://{site}")

    migrate_cmd = " ".join([*bench.app_manager.bench_cli_cmd, "--site", site, "migrate"])
    try:
        bench.app_manager._container_run(migrate_cmd)  # noqa: SLF001 -- same cross-module exec helper as _installed_frappe_version above
    except Exception as e:
        raise DbFileRestoreError(
            bench.name,
            f"{db_file.name} loaded into {site}, but bench migrate failed: {_cause_line(e)}",
        ) from e

    output.effect(f"Restored {db_file.name} into {site} and ran bench migrate")
