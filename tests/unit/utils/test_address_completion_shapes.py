"""Completion offers the same address shapes the command accepts, and the menu offers.

The interactive menu learned to offer `BENCH/all` where a command accepts it; completion did
not, so the two surfaces disagreed about one entry on exactly the commands that take it
(`tools enable`, `apps add`). A reserved word nothing completes reads like a word that does not
exist.
"""

from unittest.mock import patch

from frappe_manager.utils import callbacks

SITES = ["store.example.com", "books.example.com"]


def _with_bench(fn, word):
    with (
        patch.object(callbacks, "_bench_names", lambda: ["shop"]),
        patch.object(callbacks, "_completable_sites", lambda bench: SITES),
    ):
        return fn(word)


def test_all_is_offered_where_the_command_accepts_it():
    assert _with_bench(callbacks.bench_site_all_autocompletion_callback, "shop/") == [
        "shop/store.example.com",
        "shop/books.example.com",
        "shop/all",
    ]


def test_all_is_not_offered_where_it_would_be_refused():
    """`fmx reset shop/all` is refused by the parser, so completing an operator into it would
    hand them a refusal they did not type."""
    assert "shop/all" not in _with_bench(callbacks.bench_site_autocompletion_callback, "shop/")


def test_a_prefix_filters_the_all_entry_like_any_other():
    assert _with_bench(callbacks.bench_site_all_autocompletion_callback, "shop/a") == ["shop/all"]


def test_before_the_separator_it_is_still_bench_completion():
    assert _with_bench(callbacks.bench_site_all_autocompletion_callback, "sh") == ["shop"]
