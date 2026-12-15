"""`fmx self skill` prints documentation and must not set the host up to do it.

An agent installing the skill file ran it against a throwaway FMX_HOME and fmx minted the home,
wrote fm_config.toml and started the shared stack, binding host ports 80 and 443. A command whose
whole job is to write text to stdout has no business provisioning anything.
"""

import os
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
FMX = str(REPO / ".venv" / "bin" / "fmx")


def test_printing_the_skill_file_provisions_nothing(tmp_path):
    home = tmp_path / "home"

    result = subprocess.run(
        [FMX, "self", "skill"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=120,
        env={**os.environ, "FMX_HOME": str(home), "DOCKER_HOST": "unix:///tmp/fmx-no-such-docker.sock"},
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.lstrip().startswith("---"), "the skill file is the whole output"
    assert not (home / "fm_config.toml").exists(), "a printer must not write the operator's config"
    assert not (home / "services").exists(), "a printer must not provision the shared stack"
