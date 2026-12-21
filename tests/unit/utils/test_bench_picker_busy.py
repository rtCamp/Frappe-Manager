"""The bench menu says which benches a command would refuse.

It offered every bench and the command then refused the busy one ("Bench ztest is busy: create
(pid 19176) is running on it"), with nothing on screen to explain the choice was never going to
work. Labelled rather than hidden: a create can finish while the menu is on screen, so the flock
stays the authority and the label is a hint.
"""

from unittest.mock import patch

from frappe_manager.utils import callbacks


class _Picker:
    """Captures the menu and chooses the entry at `index`."""

    def __init__(self, index: int):
        self.index = index
        self.choices: list[str] = []

    def print(self, *args, **kwargs):
        pass

    def prompt_fuzzy(self, **kwargs):
        self.choices = kwargs["choices"]
        return self.choices[self.index]


def _pick(index: int, busy: dict[str, str]):
    picker = _Picker(index)
    with (
        patch.object(callbacks, "_bench_names", lambda: ["ztest", "shop"]),
        patch.object(callbacks, "get_global_output_handler", lambda: picker),
        patch.object(callbacks, "update_sites_cache", lambda name: None),
        patch.object(callbacks, "busy_operation", lambda name: busy.get(name)),
        # Pinned: the real one orders by the recent-benches cache on disk, which other tests
        # write, so the menu's ORDER is not this file's subject and must not be its flake.
        patch.object(callbacks, "get_sorted_sites_list", lambda names: list(names)),
    ):
        return callbacks._pick_bench_name(), picker.choices


def test_a_busy_bench_is_labelled_with_what_holds_it():
    _, choices = _pick(0, {"ztest": "create"})

    assert any(choice.startswith("ztest") and "busy: create" in choice for choice in choices)
    assert "shop" in choices


def test_choosing_a_labelled_bench_hands_on_the_bare_name():
    """The command must receive `ztest`, never `ztest  (busy: create)` -- a label that reached
    the address parser would turn a cosmetic hint into a refusal of its own."""
    selected, _ = _pick(0, {"ztest": "create"})

    assert selected == "ztest"


def test_nothing_is_labelled_when_no_bench_is_held():
    selected, choices = _pick(0, {})

    assert choices == ["ztest", "shop"]
    assert selected == "ztest"


def test_a_lock_whose_process_is_gone_reads_as_free(tmp_path, monkeypatch):
    """`busy_operation` reads the lock file rather than gripping it, so it has to make the same
    dead-pid judgement `busy_reason` does -- otherwise a stale file would label a free bench
    busy forever."""
    from frappe_manager.utils import process_lock

    lock = tmp_path / "ztest.lock"
    lock.write_text("create (pid 999999)\n0\n")
    monkeypatch.setattr(process_lock, "bench_lock_path", lambda name: lock)

    monkeypatch.setattr(process_lock, "_pid_is_dead", lambda pid, claimed_at: True)
    assert process_lock.busy_operation("ztest") is None

    monkeypatch.setattr(process_lock, "_pid_is_dead", lambda pid, claimed_at: False)
    assert process_lock.busy_operation("ztest") == "create"
