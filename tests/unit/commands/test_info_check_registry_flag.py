"""`fmx info BENCH --check-registry` wiring: the flag must reach `Bench.info` unchanged, and
default to False so a bare `fmx info` never asks it to go live.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.commands.info import info
from frappe_manager.output_manager import set_global_output_handler
from frappe_manager.output_manager.base import OutputHandler

pytestmark = pytest.mark.timeout(15)

BENCH = "mybench.localhost"


@pytest.fixture
def world():
    output = MagicMock(spec=OutputHandler)
    set_global_output_handler(output)

    bench = MagicMock(name="Bench")
    bench.name = BENCH

    bench_cls = MagicMock(name="Bench class")
    bench_cls.get_object.return_value = bench

    ctx = SimpleNamespace(obj={"services": MagicMock(), "verbose": False})
    return SimpleNamespace(bench=bench, bench_cls=bench_cls, ctx=ctx)


def _run(world, **kwargs):
    with (
        patch("frappe_manager.commands.info.check_bench_migration_required"),
        patch("frappe_manager.commands.info.Bench", world.bench_cls),
    ):
        info(world.ctx, benchname=BENCH, **kwargs)


def test_the_flag_defaults_to_false(world):
    """A bare `fmx info` must never ask `Bench.info` to go live."""
    _run(world)
    world.bench.info.assert_called_once_with(check_registry=False)


def test_check_registry_reaches_bench_info_unchanged(world):
    _run(world, check_registry=True)
    world.bench.info.assert_called_once_with(check_registry=True)
