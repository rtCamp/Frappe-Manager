"""fmx's own images can be pointed at a fork's registry, for testing against CI-built images.

`FMX_DOCKER_IMAGE_TAG` already overrides the tag, but a fork's CI publishes under its OWN owner
(`ghcr.io/<fork>/frappe-manager-*`), which a tag cannot reach -- so without this there is no way
to run fmx against images built from the code under test.
"""

import importlib
import os
from unittest.mock import patch


def _prefix(env: dict[str, str]) -> str:
    with patch.dict(os.environ, env, clear=False):
        module = importlib.reload(importlib.import_module("frappe_manager"))
        return module.FM_IMAGE_PREFIX


def test_the_default_owner_is_the_published_one():
    """Unset, nothing changes: an operator still gets rtCamp's images."""
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FMX_IMAGE_PREFIX", None)
        assert _prefix({}) == "ghcr.io/rtcamp/frappe-manager"


def test_a_fork_registry_is_honoured():
    assert _prefix({"FMX_IMAGE_PREFIX": "ghcr.io/xieyt/frappe-manager"}) == "ghcr.io/xieyt/frappe-manager"


def test_an_empty_value_falls_back_rather_than_building_a_nameless_reference():
    """An exported-but-empty variable is the shape a shell leaves behind; treating it as a prefix
    would mint `-frappe:v1.0.0`, which pulls from Docker Hub rather than failing."""
    assert _prefix({"FMX_IMAGE_PREFIX": ""}) == "ghcr.io/rtcamp/frappe-manager"


def teardown_module():
    """Other tests import this module's constants; leave it as it was found."""
    os.environ.pop("FMX_IMAGE_PREFIX", None)
    importlib.reload(importlib.import_module("frappe_manager"))
