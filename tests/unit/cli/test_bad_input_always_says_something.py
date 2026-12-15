"""Neither a bad flag value nor a bad config line may answer with silence or a traceback.

Found by handing the config surface to a fresh agent: `--log-level banana list --json` exited 2
with zero bytes on both streams, because the envelope is declined until the callback marks the
run as wanting JSON and a global flag is refused before that runs. A `[logs] file_level` typo
crashed instead, because the handler reporting it re-read the same config to open the log.
"""

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
FMX = str(REPO / ".venv" / "bin" / "fmx")


def _run(argv: list[str], home: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [FMX, *argv],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "FMX_HOME": str(home)},
    )


def test_a_bad_global_flag_value_still_says_why_in_json_mode(tmp_path):
    result = _run(["--log-level", "banana", "list", "--json"], tmp_path / "home")

    assert result.returncode == 2
    said = result.stdout + result.stderr
    assert said.strip(), "a refusal with no reason leaves the caller nothing to act on"
    assert "banana" in said
    assert "debug" in said and "error" in said


def test_a_typo_in_the_config_is_reported_not_raised(tmp_path):
    home = tmp_path / "home"
    _run(["list"], home)

    config = home / "fm_config.toml"
    config.write_text(config.read_text().replace('file_level = "DEBUG"', 'file_level = "BOGUS"'))

    result = _run(["list"], home)

    assert "Traceback" not in result.stderr
    assert "BOGUS" in result.stdout + result.stderr
    assert "file_level" in result.stdout + result.stderr, "the message must name the line to fix"
