"""`fm self uninstall --dry-run`: the plan a caller previews is the plan a real run removes.

A1 pins three promises `--dry-run` makes: it says nothing changed, it never prints the
package-removal hint that only makes sense once the state is actually gone, and the summary it
prints is not a second, drifting copy of the one a real run prints -- both come from the same
`_print_plan` call, so a dry preview can never fall out of step with what removal actually does.
"""

import contextlib
import re
from unittest.mock import MagicMock, patch

import pytest
import typer

from frappe_manager.commands.self.uninstall import uninstall
from frappe_manager.exceptions import FrappeManagerException
from frappe_manager.output_manager import set_global_output_handler
from frappe_manager.ssl_manager.trust_store_manager import TrustStoreEntry
from frappe_manager.utils.uninstall import PathEntry, TeardownPlan

# `blocks.total` pads the label into a column instead of following it with a colon.
SUMMARY_LABEL = re.compile(r"^(Benches|Container|Networks|Volumes|Files|Images|Trust)\s")


def _run(plan: TeardownPlan, tmp_path, *, dry_run: bool) -> list[str]:
    """Drive the real command and return every printed line, in order."""
    output = MagicMock()
    output.prompt_ask.return_value = "uninstall"
    set_global_output_handler(output)
    docker = MagicMock()
    docker.volume_rm.return_value = True
    docker.network_rm.return_value = True
    with (
        patch("frappe_manager.commands.self.uninstall.plan_teardown", return_value=plan),
        patch("frappe_manager.commands.self.uninstall.CLI_DIR", tmp_path / "nonexistent"),
        patch("frappe_manager.commands.self.uninstall.DockerClient", return_value=docker),
        patch("frappe_manager.commands.self.uninstall.TrustStoreManager") as trust,
    ):
        trust.return_value.uninstall.return_value = ([], [])
        with contextlib.suppress(typer.Exit, FrappeManagerException):
            uninstall(only=None, keep_backups=False, keep_images=False, yes=True, dry_run=dry_run)
    return [str(call.args[0]) for call in [*output.print.call_args_list, *output.effect.call_args_list]]


def _full_plan(tmp_path) -> TeardownPlan:
    """One plan that exercises every summary line A1 compares: benches, containers, networks,
    volumes, files and trust all present, so an empty section can never fake a match."""
    return TeardownPlan(
        benches=["erp"],
        containers=["fm__erp__frappe"],
        networks=["fm__erp__site-network"],
        volumes=["fm__erp__fm-sockets"],
        paths=[PathEntry(tmp_path / "sites" / "erp", 2048)],
        images=["frappeproject/fm-frappe:latest"],
        trust=[TrustStoreEntry(store="nss", location=str(tmp_path / "nssdb"), key="k")],
    )


@pytest.mark.unit
class TestDryRunChangesNothing:
    def test_dry_run_reports_nothing_was_changed(self, tmp_path):
        printed = _run(_full_plan(tmp_path), tmp_path, dry_run=True)

        assert "Nothing was changed" in printed

    def test_dry_run_never_prints_the_package_removal_hint(self, tmp_path):
        """The hint ("pip uninstall frappe-manager") only makes sense once fm is actually gone --
        printing it on a preview would tell an operator to remove a package still in full use."""
        printed = _run(_full_plan(tmp_path), tmp_path, dry_run=True)

        assert not any("To remove fmx itself" in line for line in printed)


@pytest.mark.unit
class TestDryRunPlanMatchesWhatARealRunRemoves:
    def test_the_summary_lines_are_identical_between_a_preview_and_the_real_teardown(self, tmp_path):
        """Both runs plan the SAME `TeardownPlan`; if dry-run ever grew its own summary path
        instead of sharing `_print_plan`, this is what would catch the two drifting apart."""
        plan = _full_plan(tmp_path)

        dry_summary = [line for line in _run(plan, tmp_path, dry_run=True) if SUMMARY_LABEL.match(line)]
        real_summary = [line for line in _run(plan, tmp_path, dry_run=False) if SUMMARY_LABEL.match(line)]

        assert dry_summary == real_summary
        assert dry_summary  # every labelled section in _full_plan actually printed a line
