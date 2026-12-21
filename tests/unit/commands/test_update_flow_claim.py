"""`--reconfigure-common-site-config` must not claim the AI agent daemon it cannot run.

`flow_server_manager: "supervisor"` is the key that stops frappe forking its own copy. That
flag is usable without `--reconfigure-supervisor`, so on a bench whose confs predate the flow
program, writing the key would leave NOTHING running the daemon -- frappe declining to fork and
no supervisor program loaded. Measured in exactly that state on a real bench.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from frappe_manager.commands.update import _apply_common_site_config_reconfigure


def _bench(tmp_path, *, program: bool):
    bench_dir = tmp_path / "workspace" / "frappe-bench"
    (bench_dir / "sites").mkdir(parents=True)
    (bench_dir / "sites" / "common_site_config.json").write_text(json.dumps({"developer_mode": 0}))
    (bench_dir / "config").mkdir(parents=True)
    body = "[program:mybench-frappe-web]\n"
    if program:
        body += "[program:mybench-frappe-flow-server]\n"
    (bench_dir / "config" / "web.fm.supervisor.conf").write_text(body)

    config = MagicMock()
    config.get_commmon_site_config_data.return_value = {
        "developer_mode": 1,
        "flow_server_manager": "supervisor",
    }
    return SimpleNamespace(name="mybench", path=tmp_path, bench_config=config)


def _written(tmp_path) -> dict:
    return json.loads((tmp_path / "workspace" / "frappe-bench" / "sites" / "common_site_config.json").read_text())


def test_the_claim_is_dropped_when_nothing_would_run_the_daemon(tmp_path):
    output = MagicMock()

    _apply_common_site_config_reconfigure(_bench(tmp_path, program=False), output)

    written = _written(tmp_path)
    assert "flow_server_manager" not in written
    # The rest of the reconfigure still applies: this drops one key, it does not skip the work.
    assert written["developer_mode"] == 1
    said = " ".join(str(call.args[0]) for call in output.warning.call_args_list)
    assert "fmx restart mybench" in said


def test_the_claim_stands_when_a_program_is_rendered(tmp_path):
    output = MagicMock()

    _apply_common_site_config_reconfigure(_bench(tmp_path, program=True), output)

    assert _written(tmp_path)["flow_server_manager"] == "supervisor"
    assert output.warning.call_count == 0
