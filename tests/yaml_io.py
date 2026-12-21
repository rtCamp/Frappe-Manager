"""YAML for test fixtures, over ruamel.

fm declares `ruamel-yaml` and NOT PyYAML, so the suite must not reach for `import yaml` either:
PyYAML was only ever importable here because a dev-only dependency dragged it in, and a test that
relies on it passes locally while the same shape fails on a clean install.

`typ="safe"` is what makes the loaded result plain dicts/lists (ruamel's round-trip loader returns
CommentedMap/CommentedSeq, which compare equal but are not the same types a production read gets).
"""

import io
from typing import Any

from ruamel.yaml import YAML


def dump_yaml(data: Any) -> str:
    """Serialize plain Python to a YAML string (callers write it to a path themselves)."""
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = False
    stream = io.StringIO()
    yaml.dump(data, stream)
    return stream.getvalue()


def load_yaml(text: str) -> Any:
    """Parse a YAML string into plain dicts/lists."""
    return YAML(typ="safe", pure=True).load(text)
