"""`fmx bake --json`: the facts the NEXT command needs, not prose to parse.

An agent that just baked an image needs its tag and companion to drive `fmx switch` or
`fmx create --runtime image` without scraping "Baked image: ..." out of six minutes of build
output. `runtime_hint` in particular must reuse the same mount-vs-image decision `fmx bake`
already renders as prose (`_mount_bench_bake_next_step`), not re-derive it.
"""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import typer
from typer.testing import CliRunner

from frappe_manager.commands.bake import _bake_result, bake
from frappe_manager.site_manager.bench_config import BenchRuntime
from frappe_manager.site_manager.modules.bake import BakeManager

runner = CliRunner()


@pytest.fixture
def cli():
    test_app = typer.Typer()
    test_app.command("bake")(bake)
    return test_app


def _json_result(output_text: str) -> dict:
    """The one JSON document on stdout, after whatever prose the command also printed."""
    start = output_text.index("{")
    return json.JSONDecoder().raw_decode(output_text[start:])[0]["result"]


def test_json_result_reports_the_image_and_companion_that_were_built(cli, monkeypatch):
    """`image`/`nginx_image` must be the exact references bake just produced, read off bake's own
    `nginx_tag`, never re-derived from the app tag's name."""

    def fake_bake(self, tag=None, push=None, nginx_tag=None):
        built = tag or "local/x:20261202000000-abc123"
        self.nginx_tag = nginx_tag or self.default_nginx_image(built)
        self.pushed = bool(push)
        return built

    monkeypatch.setattr(BakeManager, "bake", fake_bake)
    monkeypatch.setattr("frappe_manager.site_manager.modules.bake.DockerClient", MagicMock())

    result = runner.invoke(cli, ["--apps", "frappe:version-15", "--app-image", "local/x", "--json"])

    assert result.exit_code == 0, result.output
    payload = _json_result(result.output)
    assert payload["image"] == "local/x:20261202000000-abc123"
    assert payload["nginx_image"] == "local/x-nginx:20261202000000-abc123"


def test_the_hint_names_create_because_a_bake_can_only_come_from_a_mount_bench():
    """Bake refuses an image-runtime bench before building, so the bench that just baked can
    never deploy its own image with `fmx switch`: the hint that would say so is unreachable."""
    manager = SimpleNamespace(nginx_tag="local/x-nginx:t1", pushed=False, docker_client=None)

    result = _bake_result("local/x:t1", manager, standalone=False)

    assert result["runtime_hint"] == "fmx create NAME --runtime image --app-image local/x:t1"
