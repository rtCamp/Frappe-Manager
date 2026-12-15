"""Every `--dry-run --json` document says which KIND of document it is.

A reader should not have to know, per command, whether it is holding a list of things that would
happen or a configuration that would be written. `kind` travels with the answer, so a caller
branches on data instead of on documentation that nothing can check and that goes stale.

`fmx create` is the one that differs, and deliberately: nothing exists yet, so there is no
before-and-after to list. Emitting it as a plan would mean inventing an action list create never
computes -- strings written in the payload builder rather than derived from anything, which would
quietly start lying the first time create's internals changed.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

FMX = Path(sys.executable).parent / "fmx"

# The commands whose dry run needs no host state to answer. `prune`, `delete` and `update` need a
# real bench, so they are proven on a host instead; `migrate` refuses without one.
SELF_CONTAINED = [
    ["services", "prune", "--dry-run"],
    ["self", "uninstall", "--dry-run"],
    ["ssl", "ca", "remove", "--dry-run"],
    ["services", "migrate", "--dry-run"],
]


def _result(argv: list[str]) -> dict:
    """One real run, through the installed entry point, reading only stdout."""
    done = subprocess.run(  # noqa: S603
        [str(FMX), *argv, "--json"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    envelope = json.loads(done.stdout)
    assert envelope["ok"] is True, envelope.get("error")
    return envelope["result"]


@pytest.mark.integration
@pytest.mark.skipif(not FMX.exists(), reason="needs the installed entry point")
@pytest.mark.parametrize("argv", SELF_CONTAINED, ids=lambda a: " ".join(a))
def test_a_dry_run_says_it_is_a_plan(argv):
    assert _result(argv)["kind"] == "plan"


@pytest.mark.integration
@pytest.mark.skipif(not FMX.exists(), reason="needs the installed entry point")
def test_a_dry_run_document_never_arrives_unlabelled():
    """The property a caller depends on: it can always branch, whatever it asked for."""
    for argv in SELF_CONTAINED:
        assert "kind" in _result(argv), argv


@pytest.mark.integration
@pytest.mark.skipif(not FMX.exists(), reason="needs the installed entry point")
@pytest.mark.parametrize(
    "argv",
    [["services", "prune", "--dry-run"], ["services", "migrate", "--dry-run"]],
    ids=lambda a: " ".join(a),
)
def test_a_bare_host_still_answers_the_envelope(argv, tmp_path):
    """On a host with no shared services the dry run exits 0 with an envelope, never with an
    empty stdout and prose on stderr -- the shape the gate's first CI run caught (bare runner,
    no ~/frappe), invisible on any developer machine that has a real install."""
    import os

    done = subprocess.run(  # noqa: S603
        [str(FMX), *argv, "--json"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
        # FMX_HOME too, and emptied from the environment is not enough: the suite sets a shared
        # FMX_HOME (pyproject) to keep tests off the real ~/frappe, and FMX_HOME WINS over
        # FRAPPE_MANAGER_HOME -- so setting only the legacy name sent this bare-host check at a
        # directory other tests had already filled, and `status` was absent rather than
        # `not_installed`.
        env={**os.environ, "FMX_HOME": str(tmp_path / "frappe"), "FRAPPE_MANAGER_HOME": str(tmp_path / "frappe")},
    )
    assert done.returncode == 0, done.stderr
    envelope = json.loads(done.stdout)
    assert envelope["ok"] is True
    assert envelope["result"]["kind"] == "plan"
    assert envelope["result"]["status"] == "not_installed"
