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


def proxy_vhost_text() -> str:
    """The front proxy's rendered vhost config, read fresh every call -- the only way to
    know which container IPs it is ACTUALLY routing to, as opposed to which ones a
    container add/remove was merely supposed to produce by now."""
    out = run_command_with_exit_code(
        ["docker", "exec", DEFAULT_PROXY_NAME, "cat", PROXY_VHOST_PATH],
        stream=False,
        capture_output=True,
        expected_failure=True,
    )
    return "".join(out.stdout)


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
    wait outright."""
    end = time.monotonic() + deadline
    while True:
        try:
            if satisfied(proxy_vhost_text()):
                return True
        except Exception:
            pass
        if time.monotonic() >= end:
            return False
        time.sleep(poll_interval)


def wait_for_proxy_ip(ip: str, present: bool, deadline: float, poll_interval: float = PROXY_POLL_INTERVAL) -> bool:
    """Block until the front proxy's rendered config lists (``present=True``) or drops
    (``present=False``) ``ip``, up to ``deadline`` seconds. docker-gen (bundled in
    jwilder/nginx-proxy) re-renders on a container add/remove/connect/disconnect/die event with a
    100-500ms debounce (`-wait 100ms:500ms`), so this polls for it instead of sleeping a guessed
    duration."""
    return _wait_for_proxy_render(lambda cfg: (ip in cfg) == present, deadline, poll_interval)


def wait_for_proxy_text(texts, deadline: float, poll_interval: float = PROXY_POLL_INTERVAL) -> bool:
    """Block until the front proxy's rendered config contains ``texts`` (one marker string, or
    every marker in an iterable of them), up to ``deadline`` seconds.

    For a hostname or a certificate path rather than a container IP: `domain add`/`ssl add` leave
    the bench nginx's own address untouched (no container is replaced), so `wait_for_proxy_ip`
    proves nothing about whether the alias or certificate just written is actually live. The
    markers this is called with are docker-gen's own upstream comment (`# <domain>/`, the one
    `proxy_backend_domains` already parses) and the `ssl_certificate <path>;` directive it emits
    once a cert exists at render time -- both exact enough that one domain's marker is never a
    substring of another's."""
    wanted = [texts] if isinstance(texts, str) else list(texts)
    return _wait_for_proxy_render(lambda cfg: all(t in cfg for t in wanted), deadline, poll_interval)
