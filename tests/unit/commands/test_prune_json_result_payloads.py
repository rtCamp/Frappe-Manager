"""`--json` on `fmx prune` and `fmx services prune`: the plan a dry run prints and the
result a real run reports, both as a document instead of prose only.

B36 regression guard: a path `shutil.rmtree(ignore_errors=True)` silently failed to remove
must land in `failed_paths`, never get counted toward `reclaimed_bytes`.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.commands.prune import PruneCategory, prune
from frappe_manager.commands.services.prune import prune_services
from frappe_manager.output_manager import set_global_output_handler
from frappe_manager.output_manager.base import OutputHandler

pytestmark = pytest.mark.timeout(15)

BENCH = "prune-json-test-bench"
_FM_PRUNE = SimpleNamespace(keep_backup_sessions=5, keep_log_archives=5, rotate_logs_over="10M")


def _session(root, name: str, size: int):
    session = root / "backups" / "migrations" / name
    session.mkdir(parents=True)
    (session / "dump.sql").write_bytes(b"x" * size)
    return session


def _payload(output):
    return output.print_data.call_args.args[0]


class TestBenchPrune:
    def _run(self, tmp_path, **kwargs):
        output = MagicMock(spec=OutputHandler)
        set_global_output_handler(output)

        bench = MagicMock(name="Bench")
        bench.path = tmp_path
        bench.bench_config.prune = None
        bench_cls = MagicMock()
        bench_cls.get_object.return_value = bench

        ctx = SimpleNamespace(obj={"services": MagicMock(), "fm_config_manager": SimpleNamespace(prune=_FM_PRUNE)})
        with patch("frappe_manager.commands.prune.Bench", bench_cls):
            prune(
                ctx,
                benchname=BENCH,
                only=[PruneCategory.backups],
                keep_backups=0,
                yes=True,
                json_result=True,
                **kwargs,
            )
        return output

    def test_dry_run_plan_names_a_stale_session_path_and_its_raw_byte_count(self, tmp_path):
        """The plan carries the RAW byte count the prose total is summed from, not "~4.0 KB"."""
        session = _session(tmp_path, "stale", 4096)

        output = self._run(tmp_path, dry_run=True)

        backups = next(c for c in _payload(output)["categories"] if c["category"] == "backups")
        row = backups["sessions"][0]
        assert str(session) in row["paths"]
        assert row["bytes"] == 4096

    def test_real_run_reports_a_path_it_could_not_remove_not_counted_as_reclaimed(self, tmp_path):
        """A session rmtree silently fails on must show up in failed_paths, not inflate reclaimed_bytes."""
        good = _session(tmp_path, "good", 100)
        bad = _session(tmp_path, "bad", 200)
        real_rmtree = __import__("shutil").rmtree

        def fake_rmtree(path, *args, **kwargs):
            if path == bad:
                return None
            return real_rmtree(path, *args, **kwargs)

        with patch("frappe_manager.utils.prune.shutil.rmtree", fake_rmtree):
            output = self._run(tmp_path, dry_run=False)

        result = _payload(output)
        assert result["reclaimed_bytes"] == 100
        assert str(bad) in result["failed_paths"]
        assert str(good) not in result["failed_paths"]


class TestServicesPrune:
    def _run(self, tmp_path, **kwargs):
        output = MagicMock(spec=OutputHandler)
        set_global_output_handler(output)

        ctx = SimpleNamespace(obj={"fm_config_manager": SimpleNamespace(prune=_FM_PRUNE)})
        with (
            patch("frappe_manager.commands.services.prune.CLI_DIR", tmp_path),
            patch("frappe_manager.commands.services.prune.CLI_SERVICES_DIRECTORY", tmp_path / "services"),
        ):
            prune_services(ctx, only="backups", keep_backups=0, yes=True, json_result=True, **kwargs)
        return output

    def test_dry_run_plan_names_a_stale_session_path_and_its_raw_byte_count(self, tmp_path):
        """Same contract as the bench command: raw bytes, not a formatted size, in the plan."""
        session = _session(tmp_path, "stale", 2048)

        output = self._run(tmp_path, dry_run=True)

        backups = next(c for c in _payload(output)["categories"] if c["category"] == "backups")
        row = backups["sessions"][0]
        assert str(session) in row["paths"]
        assert row["bytes"] == 2048

    def test_real_run_reports_a_path_it_could_not_remove_not_counted_as_reclaimed(self, tmp_path):
        """B36: the host-tier prune must not count a session its own rmtree left behind."""
        good = _session(tmp_path, "good", 300)
        bad = _session(tmp_path, "bad", 700)
        real_rmtree = __import__("shutil").rmtree

        def fake_rmtree(path, *args, **kwargs):
            if path == bad:
                return None
            return real_rmtree(path, *args, **kwargs)

        with patch("frappe_manager.utils.prune.shutil.rmtree", fake_rmtree):
            output = self._run(tmp_path, dry_run=False)

        result = _payload(output)
        assert result["reclaimed_bytes"] == 300
        assert str(bad) in result["failed_paths"]
        assert str(good) not in result["failed_paths"]
