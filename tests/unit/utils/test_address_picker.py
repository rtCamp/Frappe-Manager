"""The menu offers the address shape the command accepts.

`ssl add` already worked this way: it takes `BENCH(/DOMAIN)` and asks for the domain half
rather than choosing one. The `BENCH(/SITE)` commands did not -- on a three-site bench a bare
address silently meant the first site, measured on a real bench serving three.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from frappe_manager.utils import callbacks

SITES = ["store.example.com", "trade.example.com", "books.example.com"]


class _Menu:
    def __init__(self, answer_index: int = 0):
        self.answer_index = answer_index
        self.seen: list[list[str]] = []

    def print(self, *args, **kwargs):
        pass

    def prompt_fuzzy(self, **kwargs):
        self.seen.append(kwargs["choices"])
        return kwargs["choices"][self.answer_index]


@pytest.fixture
def menu(monkeypatch):
    m = _Menu()
    monkeypatch.setattr(callbacks, "get_global_output_handler", lambda: m)
    monkeypatch.setattr(callbacks, "_recorded_sites", lambda bench: SITES)
    return m


def test_the_menu_lists_every_site_the_bench_records(menu):
    callbacks._pick_site_part("shop", allow_all=False, allow_bare=True)

    assert menu.seen[0] == ["shop", *(f"shop/{site}" for site in SITES)]


def test_all_is_offered_only_where_the_command_accepts_it(menu):
    callbacks._pick_site_part("shop", allow_all=True, allow_bare=False)
    assert menu.seen[0] == [*(f"shop/{site}" for site in SITES), "shop/all"]

    callbacks._pick_site_part("shop", allow_all=False, allow_bare=False)
    assert "shop/all" not in menu.seen[1]


def test_choosing_the_bare_bench_entry_means_no_site(menu):
    """`fmx auth status shop` answers bench-wide rather than naming a site (measured), so that
    meaning has to stay reachable from the menu."""
    menu.answer_index = 0

    assert callbacks._pick_site_part("shop", allow_all=False, allow_bare=True) is None


def test_choosing_a_site_returns_the_site_half_only(menu):
    menu.answer_index = 1

    assert callbacks._pick_site_part("shop", allow_all=False, allow_bare=True) == SITES[0]


def test_a_single_site_bench_is_not_asked(monkeypatch):
    """One site and no other meaning is not a question -- it would be a keystroke that can only
    be answered one way."""
    m = _Menu()
    monkeypatch.setattr(callbacks, "get_global_output_handler", lambda: m)
    monkeypatch.setattr(callbacks, "_recorded_sites", lambda bench: ["only.example.com"])

    assert callbacks._pick_site_part("shop", allow_all=False, allow_bare=False) is None
    assert m.seen == []


def test_a_bench_named_on_the_command_line_is_never_asked_about(monkeypatch):
    """The second menu follows the first. Someone who typed `fmx reset shop` chose the bare
    address deliberately, and someone standing in a bench directory did too."""
    m = _Menu()
    monkeypatch.setattr(callbacks, "get_global_output_handler", lambda: m)
    monkeypatch.setattr(callbacks, "_resolve_bench", lambda value: "shop")
    monkeypatch.setattr(callbacks, "_parse_or_refuse", lambda ctx, v: SimpleNamespace(bench=v, site=None))
    ctx = MagicMock()
    ctx.obj = {}

    callbacks._resolve_bench_site(ctx, "shop", allow_all=False)

    assert m.seen == []
