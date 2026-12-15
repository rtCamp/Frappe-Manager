"""A half-created bench gets the same named refusal from maintenance as from everywhere else.

Measured on a real host: `fmx maintenance status repro-z43` answered "⛔ Unexpected Error [Errno 2]
No such file or directory: '…/bench_config.toml'" -- no bench name, no way out -- while `fmx info`
on the same bench named it and offered `fmx delete`. The raw read was the only one left.
"""

import pytest

from frappe_manager.commands.maintenance._helpers import _bench_domains
from frappe_manager.site_manager.exceptions import BenchConfigNotFoundError


def test_reading_a_benchs_domains_without_a_config_names_the_bench_and_the_way_out(tmp_path, monkeypatch):
    monkeypatch.setattr("frappe_manager.commands.maintenance._helpers.CLI_BENCHES_DIRECTORY", tmp_path)
    (tmp_path / "halfmade").mkdir()

    with pytest.raises(BenchConfigNotFoundError) as refusal:
        _bench_domains("halfmade")

    said = str(refusal.value)
    assert "halfmade" in said
    assert "fmx delete halfmade --yes" in said
