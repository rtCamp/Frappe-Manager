"""Shared wait for the SHARED front proxy (container `fm_nginx-proxy`) to pick up a container IP.

Extracted out of `DeployOrchestrator`, which held the only prior implementation (used by
`fmx switch`/`fmx restart --rolling`'s web-tier swap): `fmx create`/`fmx start` need the same
confirmation after they recreate a bench's own nginx container, without pulling in the whole
deploy pipeline for it.
"""

import time

from frappe_manager.docker.docker_client import DockerClient
from frappe_manager.utils.docker import run_command_with_exit_code
from frappe_manager.utils.network import DEFAULT_NETWORK_NAME, DEFAULT_PROXY_NAME

# Where jwilder/nginx-proxy (container `fm_nginx-proxy`) writes its rendered vhost config --
# the only ground truth for which container IPs it is actually routing to right now.
PROXY_VHOST_PATH = "/etc/nginx/conf.d/default.conf"
PROXY_POLL_INTERVAL = 0.2


def proxy_vhost_text(timeout: float | None = None) -> str:
    """The front proxy's rendered vhost config, read fresh every call -- the only way to
    know which container IPs it is ACTUALLY routing to, as opposed to which ones a
    container add/remove was merely supposed to produce by now.

    ``timeout`` bounds the `docker exec` itself, not just the caller's retry loop: a paused,
    overloaded or wedged `fm_nginx-proxy` makes `docker exec` block indefinitely, and an
    unbounded call here would never let `_wait_for_proxy_render` reach its own deadline check
    below. Passing None (the default) leaves it unbounded for any caller that truly wants that;
    every caller in this module always passes the remaining deadline instead."""
    out = run_command_with_exit_code(
        ["docker", "exec", DEFAULT_PROXY_NAME, "cat", PROXY_VHOST_PATH],
        stream=False,
        capture_output=True,
        expected_failure=True,
        timeout=timeout,
    )
    # `out.stdout` is one element per LINE with its own newline already stripped (the reader
    # thread that built it splits on `\n`/`\r` and discards the separator), so joining on "" ran
    # every line of the file into one another with no boundary left at all. `_upstream_block`'s
    # `"\n}"` search then never matched, so it fell through to "rest of the string", and
    # `upstream_has_live_server`'s `splitlines()` saw the entire remainder of the config as a
    # SINGLE line -- reporting not-live for a domain whose `server host:port;` member was sitting
    # right there from the very first read. Rejoining with "\n" is what makes both of those
    # line-based checks see the same line structure the file actually has on disk.
    return "\n".join(out.stdout)


def container_network_ip(docker: DockerClient, container_id: str, network: str = DEFAULT_NETWORK_NAME) -> str | None:
    """``container_id``'s address on ``network``, or None once it is no longer attached."""
    try:
        networks = docker.container_inspect(container_id, format="{{json .NetworkSettings.Networks}}")
    except Exception:
        return None
    return (networks or {}).get(network, {}).get("IPAddress") or None


def _wait_for_proxy_render(satisfied, deadline: float, poll_interval: float = PROXY_POLL_INTERVAL) -> bool:
    """Block until the front proxy's rendered config satisfies ``satisfied(config_text)``, up to
    ``deadline`` seconds. False means it never confirmed -- callers must fail or warn, not proceed
    as if the proxy had already caught up. A failed read proves nothing (docker-gen mid-render,
    the container briefly gone), so it is treated as not-yet-satisfied rather than failing the
    wait outright -- the same treatment a read killed for running past its own remaining budget
    gets below, since a frozen `fm_nginx-proxy` proves nothing either."""
    end = time.monotonic() + deadline
    while True:
        # Never longer than what is left: an unbounded (or merely long) read here is exactly
        # what let a paused/wedged proxy hang this loop forever before -- the deadline check
        # just below it could never run while the read itself was still stuck.
        remaining = max(end - time.monotonic(), 0.0)
        try:
            if satisfied(proxy_vhost_text(timeout=remaining)):
                return True
        except Exception:
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(poll_interval)


def _upstream_live_ips(config_text: str, domain: str) -> set[str]:
    """Every address docker-gen currently lists as a LIVE `server host:port;` member of
    ``domain``'s OWN upstream block -- never the container's IP merely appearing somewhere else
    in the file. `fm_nginx-proxy` is a SHARED singleton: one rendered config holds an upstream
    block per bench/domain it fronts, often a dozen at once on a busy host, so an IP is only
    proof of anything when it names a live member of THIS domain's own block -- it can
    otherwise be a prefix of some OTHER address, sit in a comment, or belong to a completely
    unrelated bench's upstream a few lines down."""
    block = _upstream_block(config_text, domain)
    if block is None:
        return set()
    ips: set[str] = set()
    for line in block.splitlines():
        stripped = line.strip()
        if stripped.startswith("server ") and not stripped.endswith("down;"):
            addr = stripped[len("server ") :].rstrip(";")
            ips.add(addr.rsplit(":", 1)[0] if ":" in addr else addr)
    return ips


def wait_for_proxy_upstream_ip(
    domain: str, ip: str, present: bool, deadline: float, poll_interval: float = PROXY_POLL_INTERVAL
) -> bool:
    """Block until ``domain``'s own upstream block in the front proxy's rendered config lists
    (``present=True``) or drops (``present=False``) ``ip`` as a LIVE member, up to ``deadline``
    seconds. docker-gen (bundled in jwilder/nginx-proxy) re-renders on a container
    add/remove/connect/disconnect/die event with a 100-500ms debounce (`-wait 100ms:500ms`), so
    this polls for it instead of sleeping a guessed duration.

    Replaces a whole-file ``ip in config_text`` search (every caller used to run): on this
    SHARED proxy that substring can be satisfied by an entirely different bench's live address,
    by ``ip`` merely being a prefix of some OTHER member's (`10.1.0.1` inside `10.1.0.15`), or by
    a comment -- none of which say anything about whether THIS domain's replica is reachable.
    Scoping to ``domain``'s own upstream block and to actual `server` members closes all three."""
    return _wait_for_proxy_render(
        lambda cfg: (ip in _upstream_live_ips(cfg, domain)) == present, deadline, poll_interval
    )


def wait_for_proxy_text(texts, deadline: float, poll_interval: float = PROXY_POLL_INTERVAL) -> bool:
    """Block until the front proxy's rendered config contains ``texts`` (one marker string, or
    every marker in an iterable of them), up to ``deadline`` seconds.

    For a certificate path rather than a container IP: `ssl add` places the cert on disk and HUPs
    docker-gen to re-render, without replacing any container, so `wait_for_proxy_upstream_ip` has
    no new address to wait for. The marker this is called with is the `ssl_certificate <path>;`
    directive docker-gen emits once a cert exists at render time -- exact enough that one
    domain's path is never a substring of another's.

    NOT used for a new alias (`domain add`): see `wait_for_proxy_upstream_live`, which checks for
    a live member instead of docker-gen's header comment alone."""
    wanted = [texts] if isinstance(texts, str) else list(texts)
    return _wait_for_proxy_render(lambda cfg: all(t in cfg for t in wanted), deadline, poll_interval)


def _upstream_block(config_text: str, domain: str) -> str | None:
    """The text strictly between docker-gen's `upstream <domain> {` line and its closing `}`,
    or None if ``domain`` has no upstream block at all."""
    marker = f"upstream {domain} {{"
    start = config_text.find(marker)
    if start == -1:
        return None
    start += len(marker)
    end = config_text.find("\n}", start)
    return config_text[start:end] if end != -1 else config_text[start:]


def upstream_has_live_server(config_text: str, domain: str) -> bool:
    """True once ``domain``'s upstream block carries an actual `server host:port;` member, not
    just docker-gen's own header comment (`# <domain>/`) above it.

    docker-gen writes the comment and the upstream block together as soon as it has MATCHED a
    container to the host, but the container needs its OWN IP on the shared frontend network to
    get a `server` line -- a container recreate (`domain add` force-recreates the bench nginx
    container so it picks up the new `VIRTUAL_HOST`) attaches networks after the container
    starts, so a render that lands in that gap writes the comment with an empty upstream. nginx
    answers every request to an empty upstream 502 -- immediately, not a timeout -- so a marker
    check that stops at the comment reports success for a domain nothing can reach yet.

    An upstream with NO live member still gets one `server` line, not zero: nginx-proxy's own
    template refuses to emit an empty `upstream {}` block (nginx-proxy/nginx-proxy#1105), and
    fills it with `server 127.0.0.1 down;` instead -- `_upstream_live_ips` already excludes it by
    name, since `down` is the one nginx directive that marks a server permanently unusable,
    never emitted on a genuinely live member."""
    return bool(_upstream_live_ips(config_text, domain))


def wait_for_proxy_upstream_live(domains, deadline: float, poll_interval: float = PROXY_POLL_INTERVAL) -> bool:
    """Block until every one of ``domains`` (one hostname, or an iterable of them) has a LIVE
    upstream member in the front proxy's rendered config, up to ``deadline`` seconds -- what
    `domain add` needs: a brand new alias answers 502 from an empty upstream until docker-gen's
    NEXT render adds the member, and `wait_for_proxy_text`'s header-comment check is satisfied
    before that happens."""
    wanted = [domains] if isinstance(domains, str) else list(domains)
    return _wait_for_proxy_render(lambda cfg: all(upstream_has_live_server(cfg, d) for d in wanted), deadline, poll_interval)
