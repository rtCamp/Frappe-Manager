"""Starting a container must not reach the registry unless the caller asked it to.

`compose up` defaults to `--pull missing`, which sounds harmless and is not: a digest-pinned
image that arrived by `docker load` has its RepoDigests dropped, so docker reports it absent and
"missing" silently re-fetches bytes that are already on the host. Seven call sites inherited that
default, among them `fmx update`, enabling telemetry, and recreating the global proxy, so routine
commands contacted the registry on a host where `self update-images` reported everything current.
"""

import ast
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[3] / "frappe_manager"


def _compose_up_calls():
    for path in SOURCE.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "up":
                continue
            target = node.func.value
            if isinstance(target, ast.Attribute) and target.attr == "compose":
                yield path.relative_to(SOURCE.parent), node


def test_the_wrapper_refuses_to_pull_unless_asked():
    """The default is the thing that matters: a call site added later cannot reach the registry
    by omission, only by saying so."""
    import inspect

    from frappe_manager.docker.docker_compose import DockerComposeWrapper

    signature = inspect.signature(DockerComposeWrapper.up)

    assert signature.parameters["pull"].default == "never"


def test_every_deliberate_pull_says_so_out_loud():
    """A call site that wants the registry must name the policy, so the choice is visible in
    review rather than inherited.

    The global-DB rollback ladder in the 1.0.0 migration is the one place allowed to fall back to
    the registry: it restarts an engine whose image may only ever have been loaded, and refusing
    would leave the host with no database at all.
    """
    pulling = []

    for path, call in _compose_up_calls():
        for keyword in call.keywords:
            if keyword.arg != "pull":
                continue
            # A forwarded `pull=pull` is its caller's choice, not a literal to judge here; that
            # parameter carries its own "never" default.
            if not isinstance(keyword.value, ast.Constant):
                continue
            if keyword.value.value != "never":
                pulling.append(f"{path}:{call.lineno}")

    assert pulling, "the rollback ladder's deliberate pulls should still be found by this walk"
    assert all("migrate_1_0_0.py" in entry for entry in pulling), pulling
