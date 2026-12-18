"""Two test files that share a basename stop the ENTIRE suite from running.

pytest imports test modules by basename when the directories carry no `__init__.py`, and ours
do not. A second `test_address_completion.py` under a different folder therefore did not fail
its own tests: it aborted collection with "import file mismatch", 24 deselected and zero tests
executed, while the real failures underneath it sat unseen through several CI runs.

The cost of that is measured in whole runs, so the collision is caught here by name rather than
left to whoever next adds a file.

The collision is only real where the directories are NOT packages: a folder carrying an
`__init__.py` gives its modules a unique dotted path, which is why the two
`test_up_resolving_loaded_images.py` files coexist happily while the two
`test_address_completion.py` files did not.
"""

from collections import defaultdict
from pathlib import Path

TESTS_ROOT = Path(__file__).resolve().parent.parent


def _module_id(path: Path) -> str:
    """What pytest imports this file as: the dotted path built from the package directories
    directly above it, stopping at the first one with no `__init__.py`, which is the basedir
    pytest itself stops at."""
    parts = [path.stem]
    for parent in path.parents:
        if parent == TESTS_ROOT or not (parent / "__init__.py").exists():
            break
        parts.insert(0, parent.name)
    return ".".join(parts)


def test_no_two_test_modules_claim_the_same_import_name():
    by_name: defaultdict[str, list[str]] = defaultdict(list)
    for path in TESTS_ROOT.rglob("test_*.py"):
        by_name[_module_id(path)].append(str(path.relative_to(TESTS_ROOT)))

    collisions = {name: sorted(paths) for name, paths in by_name.items() if len(paths) > 1}
    assert not collisions, (
        "these test files would be imported under the same name, which aborts collection for "
        f"the WHOLE suite rather than failing on its own: {collisions}. Rename one, or make "
        "their directories packages."
    )
