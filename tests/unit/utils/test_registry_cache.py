"""`frappe_manager.utils.registry_cache`: the cache `fmx info` reads instead of asking the
registry live, and that `fmx info --check-registry` / `fmx self update-images --check` write.

A missing or corrupt cache file must degrade to "nothing known" rather than raise: this cache is
an optional nicety riding alongside a real lookup, and must never turn a cold cache or a
hand-edited file into a command failure.
"""

import json

import pytest

from frappe_manager.utils import registry_cache


@pytest.fixture(autouse=True)
def _cache_path(tmp_path, monkeypatch):
    path = tmp_path / "registry_digests.json"
    monkeypatch.setattr(registry_cache, "REGISTRY_CACHE_PATH", path)
    return path


def test_a_reference_with_no_cache_file_at_all_answers_nothing_known():
    assert registry_cache.read_registry_cache("ghcr.io/acme/shop:prod") is None


def test_a_corrupt_cache_file_answers_nothing_known_not_a_crash(_cache_path):
    _cache_path.write_text("{not json")
    assert registry_cache.read_registry_cache("ghcr.io/acme/shop:prod") is None


@pytest.mark.parametrize(
    "entry",
    [
        {"digest": 1, "checked_at": None},
        {"digest": None, "checked_at": "2026-01-01T00:00:00+00:00"},
        {"digest": ["sha256:aa"], "checked_at": "2026-01-01T00:00:00+00:00"},
    ],
    ids=["number", "null", "list"],
)
def test_a_parseable_entry_of_the_wrong_type_answers_nothing_known(_cache_path, entry):
    """Valid JSON carrying a non-string digest used to reach the card and raise on `.partition`,
    taking `fmx info` down over a cosmetic row. Unparseable files were covered; this shape was
    not, and it is the one a hand edit produces."""
    _cache_path.write_text(json.dumps({"ghcr.io/acme/shop:prod": entry}))

    assert registry_cache.read_registry_cache("ghcr.io/acme/shop:prod") is None


def test_a_cache_file_missing_the_asked_for_reference_answers_nothing_known(_cache_path):
    _cache_path.write_text(json.dumps({"other:ref": {"digest": "sha256:aa", "checked_at": "2026-01-01T00:00:00+00:00"}}))
    assert registry_cache.read_registry_cache("ghcr.io/acme/shop:prod") is None


def test_write_then_read_roundtrips_the_digest_and_timestamp():
    registry_cache.write_registry_cache("ghcr.io/acme/shop:prod", "sha256:" + "ab" * 32)

    digest, checked_at = registry_cache.read_registry_cache("ghcr.io/acme/shop:prod")

    assert digest == "sha256:" + "ab" * 32
    assert checked_at  # a real ISO timestamp was recorded, not left blank


def test_writing_one_reference_does_not_disturb_another_already_cached(_cache_path):
    registry_cache.write_registry_cache("a:1", "sha256:" + "aa" * 32)
    registry_cache.write_registry_cache("b:1", "sha256:" + "bb" * 32)

    assert registry_cache.read_registry_cache("a:1")[0] == "sha256:" + "aa" * 32
    assert registry_cache.read_registry_cache("b:1")[0] == "sha256:" + "bb" * 32


def test_write_to_an_unwritable_directory_is_silent_not_raised(tmp_path, monkeypatch):
    """A full disk or a stray permission bit must not turn a cache write -- a nicety riding
    alongside a real registry lookup -- into a command failure."""
    monkeypatch.setattr(registry_cache, "REGISTRY_CACHE_PATH", tmp_path / "missing-parent" / "nested" / "cache.json")
    monkeypatch.setattr(
        registry_cache,
        "write_text_atomic",
        lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")),
    )

    registry_cache.write_registry_cache("ghcr.io/acme/shop:prod", "sha256:" + "ab" * 32)  # must not raise
