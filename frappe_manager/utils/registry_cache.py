"""Cache of the registry's last-known answer for an image reference.

`fmx info BENCH` used to ask the registry live on every invocation: measured at 1.9s of a 2.1s
total on a healthy host, and up to 8s on one whose network black-holes instead of failing fast.
Every comparable CLI (`gh`, npm's update-notifier) answers from a cached result and only goes
live on request, so this is that cache.

Written by the two things that already contact the registry: `BenchInfo._newer_build(...,
live=True)` (`fmx info BENCH --check-registry`) and `describe_docker_images` (`fmx self
update-images --check`). Read by everything else, including a bare `fmx info BENCH`, which must
never block on the network.

Keyed by the full image REFERENCE (repository:tag), not just the repository: two benches can run
different tags of the same repository, and whether EACH is current is an independent question.
"""

import json
from datetime import datetime, timezone

from frappe_manager import CLI_CACHE_PATH
from frappe_manager.utils.atomic_write import write_text_atomic

REGISTRY_CACHE_PATH = CLI_CACHE_PATH / "registry_digests.json"


def read_registry_cache(reference: str) -> tuple[str, str] | None:
    """``(digest, checked_at)`` fm last saw the registry publish for ``reference``, or None when
    nothing has ever checked it.

    A missing, unreadable or malformed cache file answers the same None a reference that was
    simply never checked would: this cache is an optional nicety riding alongside the real
    lookup, and a hand-edited or half-written file must never turn into a command failure.
    """
    try:
        raw = json.loads(REGISTRY_CACHE_PATH.read_text())
        entry = raw[reference]
        digest, checked_at = entry["digest"], entry["checked_at"]
    except Exception:
        return None
    # Types checked, not just presence: a hand-edited `{"digest": 1}` parses as JSON and then
    # raises on the first `.partition` in the card, taking `fmx info` down over a cosmetic row,
    # which is the exact failure the promise above exists to prevent.
    if not isinstance(digest, str) or not isinstance(checked_at, str):
        return None
    return digest, checked_at


def write_registry_cache(reference: str, digest: str) -> None:
    """Record ``digest`` as the registry's answer for ``reference``, learned right now (UTC).

    Best-effort and silent on any failure: whoever just paid for the live lookup must not lose
    its result over a cache write that a full disk or a stray permission bit refuses.
    """
    try:
        raw = json.loads(REGISTRY_CACHE_PATH.read_text()) if REGISTRY_CACHE_PATH.exists() else {}
    except Exception:
        raw = {}
    raw[reference] = {"digest": digest, "checked_at": datetime.now(timezone.utc).isoformat()}
    try:
        REGISTRY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        write_text_atomic(REGISTRY_CACHE_PATH, json.dumps(raw))
    except Exception:
        pass
