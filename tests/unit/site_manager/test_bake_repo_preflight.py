"""Contract test for B158: `fm bake`'s provision path (the default, `--source provision`)
refuses before any build-context work -- no skeleton seeded, no base image copied apart, no
container run -- when one of its apps fails the existence/auth preflight. `--source workspace`
never clones (it snapshots the bench's on-disk tree) and is out of scope for this check; the
classification itself (network/not-found/auth) is pinned in
tests/unit/site_manager/test_app_config.py, not here."""

from unittest.mock import MagicMock

import pytest

from frappe_manager.site_manager.bench_config import (
    AppBatchValidationResult,
    AppConfig,
    AppValidationResult,
    BenchConfig,
    FMBenchEnvType,
)
from frappe_manager.site_manager.modules.bake import BakeError, BakeManager


def _standalone_manager(tmp_path) -> BakeManager:
    bc = BenchConfig(
        name="x.localhost",
        developer_mode=False,
        admin_tools=False,
        environment_type=FMBenchEnvType.prod,
        root_path=tmp_path / "bench_config.toml",
        image="ghcr.io/acme/mysite",
    )
    mgr = BakeManager(bc, output_handler=MagicMock())
    mgr.docker_client = MagicMock()
    mgr.docker_client.version.return_value = {"Server": {"Arch": "amd64"}}
    return mgr


def test_an_unreachable_or_missing_repo_refuses_before_the_build_context_is_touched(tmp_path, monkeypatch):
    app = AppConfig(name="erpnext", repo="frappe/erpnext")
    mgr = _standalone_manager(tmp_path)
    mgr.bench_config.apps_list = [app]

    monkeypatch.setattr(mgr, "_assert_buildx", lambda: None)

    seeded: list[str] = []
    monkeypatch.setattr(mgr, "_seed_bench_skeleton", lambda *a, **k: seeded.append("seed"))

    failure = AppBatchValidationResult(
        results=[
            AppValidationResult(
                app_name="erpnext",
                repo="frappe/erpnext",
                ref=None,
                success=False,
                auth_method=None,
                validated_url=None,
                error_message="erpnext (frappe/erpnext): Repository not found on GitHub",
            ),
        ],
    )
    monkeypatch.setattr(
        AppConfig, "validate_repos_batch", classmethod(lambda cls, apps, token, max_workers=10: failure)
    )

    with pytest.raises(BakeError, match="1/1 repositories could not be checked"):
        mgr.bake()

    assert seeded == []  # refused before the skeleton (and everything after it) was touched
