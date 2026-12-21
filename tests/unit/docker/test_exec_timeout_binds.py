import ast
import inspect
from pathlib import Path

import pytest

from frappe_manager.docker.docker_compose import DockerComposeWrapper


def _compose_calls_passing_exec_timeout():
    """Every `<something>.compose.<verb>(..., exec_timeout=...)` written anywhere in the package.

    Found by reading the source rather than by importing and calling, because the defect this
    guards was a TypeError raised only when a rollback actually reached that line -- six call
    sites were written against `exec()`/`run()` signatures while `stop`, `up` and `pull` never
    gained the parameter, and every unit test mocked the wrapper away.
    """
    root = Path(inspect.getfile(DockerComposeWrapper)).parents[1]
    for path in root.rglob("*.py"):
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if not any(kw.arg == "exec_timeout" for kw in node.keywords):
                continue
            owner = node.func.value
            if isinstance(owner, ast.Attribute) and owner.attr == "compose":
                yield path.name, node.lineno, node.func.attr


def test_every_compose_verb_called_with_exec_timeout_accepts_it():
    """A bound passed to a verb that does not take one is a TypeError on the failure path only."""
    callsites = list(_compose_calls_passing_exec_timeout())
    assert callsites, "expected at least one bounded compose call; the sweep added several"

    unbindable = sorted(
        {
            (verb, filename, lineno)
            for filename, lineno, verb in callsites
            if "exec_timeout" not in inspect.signature(getattr(DockerComposeWrapper, verb)).parameters
        }
    )
    assert not unbindable, f"compose verbs called with exec_timeout but not accepting it: {unbindable}"


@pytest.mark.parametrize("verb", ["stop", "up", "pull", "exec", "run"])
def test_exec_timeout_is_opt_in_everywhere_it_exists(verb):
    """Unbounded stays the default: a bake or an image pull legitimately runs for tens of minutes."""
    assert inspect.signature(getattr(DockerComposeWrapper, verb)).parameters["exec_timeout"].default is None


def test_stop_keeps_compose_own_timeout_off_the_exec_bound():
    """`timeout` is compose's container-stop grace and reaches the command line; `exec_timeout`
    bounds the CLI call itself and must never be rendered as an option."""
    wrapper = DockerComposeWrapper.__new__(DockerComposeWrapper)
    wrapper.docker_compose_cmd = ["docker", "compose"]

    cmd = DockerComposeWrapper.stop.__wrapped__(wrapper, services=["global-db"], timeout=120, exec_timeout=5)

    assert "--timeout" in cmd
    assert "120" in cmd
    assert not any("exec" in part and "timeout" in part for part in cmd)
